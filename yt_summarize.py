#!/usr/bin/env python3
"""
yt_summarize.py - YouTube video summarizer.

Pipeline:
  1. Fetch captions via youtube-transcript-api (fast, free). HTTP 429 / IpBlocked is
     retried with backoff (not treated as "no captions"), then yt-dlp .vtt subtitles.
  2. If captions are still rate-limited, Groq Whisper is last resort when GROQ_API_KEY
     is set; otherwise that video fails with a rate-limit error. Truly missing captions
     still fall through to Groq or OpenRouter speech-to-text.
  3. Summarize the transcript with an OpenRouter model (concise TL;DR + key points).
  4. Deliver to Telegram (auto-split for the 4096-char limit) and save a local .md copy.
  5. After `--channels FILE`, if at least one video was newly summarized, also build a
     combined daily digest (markdown + Word). The daily job sends only the analyst brief
     via Telegram sendDocument — not the digest .docx/.md. Per-video messages stay off
     on `--channels` / orchestrated runs.

A channel URL (@handle, /channel/, /c/, /user/) lists recent uploads and summarizes
each video from the last N days (default 1, UTC rolling). `--ist-yesterday` / `--date`
use an IST calendar-day window instead (the daily 7:00 a.m. job). `--channels FILE`
runs that for many channels, one folder per channel, skipping videos already saved.
Videos longer than 90 minutes (configurable) are skipped before captions/Whisper/OpenRouter.
`--digest` rebuilds the combined digest from on-disk summaries in that same day window.
`--digest-docx` rebuilds only the Word file from an existing `digest_YYYYMMDD.md`
(no OpenRouter / no re-summarization).

Usage:
    python yt_summarize.py "https://www.youtube.com/watch?v=VIDEO_ID"
    python yt_summarize.py VIDEO_ID --no-telegram
    python yt_summarize.py VIDEO_ID --model google/gemini-2.5-flash
    python yt_summarize.py "https://www.youtube.com/@TheDuran" --days 1 --no-telegram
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
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from token_usage import (
    IST,
    as_ist,
    in_ist_window,
    ist_content_window,
    ist_yesterday_window,
    parse_iso_date,
    record_openrouter_usage,
)
from error_log import append_runtime_error, record_job_failure

load_dotenv()

# ------------------------------- configuration ------------------------------ #

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_WHISPER_MODEL = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo").strip()
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
OPENROUTER_TRANSCRIBE_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
OPENROUTER_TRANSCRIBE_MODEL = os.getenv(
    "OPENROUTER_TRANSCRIBE_MODEL", "openai/whisper-large-v3"
).strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# Words per chunk before switching from single-pass to map-reduce summarization.
# ~14k words is roughly ~18k tokens: comfortably inside a 128k-context model, and
# small enough that a very long podcast is covered evenly instead of "lost in the middle".
MAX_WORDS_SINGLE_PASS = int(os.getenv("MAX_WORDS_SINGLE_PASS", "14000"))

# Audio is split into segments this long (seconds) before Whisper, so each file
# stays far under Groq's upload limit even for a multi-hour video.
AUDIO_SEGMENT_SECONDS = int(os.getenv("AUDIO_SEGMENT_SECONDS", "600"))

TELEGRAM_LIMIT = 4000  # true cap is 4096; leave headroom.
TELEGRAM_CAPTION_LIMIT = 1024  # sendDocument caption cap.

# Fetch upload dates in this many videos per yt-dlp call.
CHANNEL_DATE_BATCH = 10

FINAL_SYSTEM = (
    "You are an expert video summarizer. Produce a faithful, concise summary in English "
    "using EXACTLY this format:\n\n"
    "TL;DR: <2-4 sentences capturing the core message>\n\n"
    "Key points:\n"
    "- <6-12 bullets covering the main arguments, claims, evidence, notable figures/numbers, "
    "predictions, and recommendations>\n\n"
    "Rules: preserve specific numbers, names, and concrete claims; no filler or repetition; "
    "do not invent anything not supported by the transcript; plain text only (no markdown "
    "beyond the '- ' bullets)."
)

DIGEST_SYSTEM = (
    "You are combining already-written YouTube video summaries into one daily digest. "
    "Produce a faithful, concise digest in English using EXACTLY this structure:\n\n"
    "TL;DR: <3-6 sentences capturing the most important themes and claims across all videos>\n\n"
    "Then one short section per channel (only channels present in the notes), each starting with:\n"
    "## <Channel name>\n"
    "<A short paragraph and/or 3-8 bullets covering that channel's videos. "
    "Name the video when it helps; keep the section brief.>\n\n"
    "Rules: start directly with TL;DR: (no document title, date heading, or preamble); "
    "use only information in the notes; do not invent claims, numbers, names, dates, or "
    "events; preserve specific numbers, names, and concrete claims; English only; no filler or "
    "repetition; do not add videos or channels that are not in the notes."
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


class SummarizerError(Exception):
    """Any expected, user-facing failure."""


class RateLimitError(SummarizerError):
    """HTTP 429 / rate-limit still failing after retries — skip this video."""


class CaptionRateLimitError(RateLimitError):
    """YouTube timedtext 429 / IpBlocked after retries and yt-dlp subtitle fetch."""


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
CHANNEL_DELAY_SECONDS = max(0.0, _env_float("CHANNEL_DELAY_SECONDS", 15.0))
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
DEFAULT_LOOKBACK_DAYS = 1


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
    """True for channel URLs / @handles; false for watch URLs and raw video IDs."""
    s = url_or_id.strip()
    if re.fullmatch(r"@[A-Za-z0-9._-]+", s):
        return True
    lower = s.lower()
    return any(token in lower for token in ("/@", "/channel/", "/c/", "/user/"))


def channel_videos_tab_url(url_or_handle: str) -> str:
    s = url_or_handle.strip()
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
    """Folder name from @handle / URL; falls back to a sanitized remnant."""
    s = url_or_handle.strip()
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


def _run_yt_dlp(args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "yt_dlp", *args]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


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
        raise SummarizerError(f"yt-dlp failed to list channel videos:\n{err}")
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

    ids: list[str] = []
    titles: dict[str, str] = {}
    for entry in entries:
        vid = entry.get("id")
        if not vid:
            continue
        ids.append(vid)
        titles[vid] = entry.get("title") or ""

    newest: dict | None = None
    matched: list[dict] = []
    past_cutoff = False
    for i in range(0, len(ids), CHANNEL_DATE_BATCH):
        if past_cutoff:
            break
        batch = ids[i:i + CHANNEL_DATE_BATCH]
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
            if window is not None:
                place = in_ist_window(info["dt"], window[0], window[1])
                if place == "too_new":
                    # Newest-first listing: today's IST uploads sit above yesterday's window.
                    continue
                if place == "in":
                    matched.append({
                        "id": vid,
                        "title": info["title"] or titles.get(vid, vid),
                        "dt": info["dt"],
                        "duration": info.get("duration"),
                    })
                    continue
                past_cutoff = True
                break
            if _in_window(info["dt"], cutoff, info["used_timestamp"]):
                matched.append({
                    "id": vid,
                    "title": info["title"] or titles.get(vid, vid),
                    "dt": info["dt"],
                    "duration": info.get("duration"),
                })
            else:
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


def extract_tldr_key_points(text: str) -> str:
    """Keep TL;DR + key points; drop title/emoji/url/boilerplate headers."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if re.match(r"^TL;DR\s*:", stripped, re.I):
            start = i
            break
        if re.match(r"^Key points\s*:", stripped, re.I):
            start = i
            break
    if start is None:
        body_lines: list[str] = []
        skipping_header = True
        for line in lines:
            s = line.strip()
            if skipping_header:
                if not s:
                    continue
                if s.startswith("http") or "youtu.be/" in s.lower() or "youtube.com/" in s.lower():
                    continue
                if s.lower().startswith("(summary"):
                    continue
                if s.startswith("🎬") or re.match(r"^#{1,6}\s+", s):
                    continue
                skipping_header = False
            body_lines.append(line)
        return "\n".join(body_lines).strip()
    body = "\n".join(lines[start:]).strip()
    cleaned: list[str] = []
    for line in body.split("\n"):
        if re.match(r"^#{1,6}\s+", line) and not re.match(
            r"^#{1,6}\s+(TL;DR|Key points)", line, re.I
        ):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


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


# ------------------------------ transcript path ----------------------------- #

_VTT_TIMESTAMP = re.compile(
    r"^\d{2}:\d{2}(?::\d{2})?[\.,]\d{3}\s+-->\s+\d{2}:\d{2}(?::\d{2})?[\.,]\d{3}"
)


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
            text = parse_vtt(path.read_text(encoding="utf-8", errors="replace"))
            if text:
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
    return caption_text_from_segments(raw)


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
) -> tuple[str, str]:
    """Captions first; Groq Whisper only after 429s or truly missing tracks.

    Fallback order: transcript-api → wait/retry → yt-dlp subs → Groq (if key set).
    """
    try:
        text, source = get_captions(video_id, lang)
    except CaptionRateLimitError:
        log(f"YouTube rate-limited captions for {video_id} (not a missing transcript).")
        if GROQ_API_KEY:
            log(f"Falling back to Groq Whisper for {video_id}.")
            return whisper_fallback(video_id, keep_audio=keep_audio), "whisper"
        raise RateLimitError(
            f"YouTube rate-limited captions for {video_id}; GROQ_API_KEY isn't set, "
            "so Whisper can't run. Wait before rerunning the batch — do not hammer timedtext."
        )
    if text:
        return text, source
    log(f"No captions/transcript for {video_id} (tracks missing or disabled).")
    return whisper_fallback(video_id, keep_audio=keep_audio), "whisper"


# ------------------------------- whisper path ------------------------------- #

def download_audio(video_id: str, workdir: Path) -> Path:
    """Download bestaudio as a compact mono 16kHz mp3 via yt-dlp (+ffmpeg)."""
    out_tmpl = str(workdir / "audio.%(ext)s")
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "bestaudio",
        "-x", "--audio-format", "mp3",
        "--postprocessor-args", "ffmpeg:-ac 1 -ar 16000 -b:a 48k",
        "--no-playlist",
        "-o", out_tmpl,
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    log("Downloading audio with yt-dlp ...")
    proc = subprocess.run(cmd, capture_output=True, text=True)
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
    use_groq = bool(GROQ_API_KEY)
    use_openrouter = bool(OPENROUTER_API_KEY)
    if not use_groq and not use_openrouter:
        raise SummarizerError(
            "This video has no captions/transcript and neither GROQ_API_KEY nor "
            "OPENROUTER_API_KEY is set, so audio transcription can't run."
        )
    if not shutil.which("ffmpeg"):
        raise SummarizerError(
            "ffmpeg wasn't found on PATH - the Whisper fallback needs it.\n"
            "  Windows:  winget install Gyan.FFmpeg   (then open a new terminal)\n"
            "  macOS:    brew install ffmpeg"
        )
    workdir = Path(tempfile.mkdtemp(prefix="ytsum_"))
    try:
        audio = download_audio(video_id, workdir)
        segments = segment_audio(audio, workdir)
        if use_groq:
            transcribe = groq_transcribe
            label = f"Groq ({GROQ_WHISPER_MODEL})"
        else:
            transcribe = openrouter_transcribe
            label = f"OpenRouter STT ({OPENROUTER_TRANSCRIBE_MODEL})"
        log(f"Transcribing {len(segments)} segment(s) via {label} ...")
        parts = []
        for idx, seg in enumerate(segments, 1):
            log(f"  segment {idx}/{len(segments)}")
            parts.append(transcribe(seg))
        text = re.sub(r"\s+", " ", " ".join(parts)).strip()
        if not text:
            raise SummarizerError("Whisper returned no text.")
        return text
    finally:
        if keep_audio:
            log(f"Audio kept at: {workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


# ------------------------------ summarization ------------------------------- #

def openrouter_chat(system: str, user: str, model: str, max_tokens: int = 1200) -> str:
    if not OPENROUTER_API_KEY:
        raise SummarizerError("OPENROUTER_API_KEY isn't set. Add it to .env.")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.3,
        "max_tokens": max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "X-Title": "yt-summarize",
    }
    last_detail = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            r = requests.post(OPENROUTER_URL, headers=headers, json=payload, timeout=300)
        except requests.RequestException as e:
            last_detail = type(e).__name__
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("OpenRouter", attempt)
            continue
        if _is_rate_limited(r):
            last_detail = f"HTTP {r.status_code}"
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("OpenRouter", attempt, r)
            continue
        if not r.ok:
            raise SummarizerError(f"OpenRouter error ({r.status_code}): {r.text[:300]}")
        data = r.json()
        if "error" in data:
            err = data["error"]
            if isinstance(err, dict) and (
                err.get("code") == 429 or "rate" in str(err.get("message", "")).lower()
            ):
                last_detail = "error.rate_limit"
                if attempt >= MAX_RETRIES:
                    break
                _sleep_backoff("OpenRouter", attempt, r)
                continue
            raise SummarizerError(f"OpenRouter error: {err}")
        record_openrouter_usage(data, model=model)
        return data["choices"][0]["message"]["content"].strip()
    raise RateLimitError(f"OpenRouter still rate-limited after {MAX_RETRIES + 1} attempts ({last_detail})")


def summarize(transcript: str, title: str, author: str, model: str) -> str:
    words = transcript.split()
    ctx = f"Video title: {title}\nChannel: {author}\n\n"

    if len(words) <= MAX_WORDS_SINGLE_PASS:
        return openrouter_chat(FINAL_SYSTEM, ctx + "Transcript:\n" + transcript, model)

    # Map-reduce for long transcripts.
    chunks = [
        " ".join(words[i:i + MAX_WORDS_SINGLE_PASS])
        for i in range(0, len(words), MAX_WORDS_SINGLE_PASS)
    ]
    log(f"Long transcript - map-reduce over {len(chunks)} chunks.")
    partials = []
    for i, chunk in enumerate(chunks, 1):
        sys_p = (
            f"You are summarizing part {i} of {len(chunks)} of a long video transcript. "
            "Extract the key points, claims, specific data/numbers, and conclusions from THIS "
            "part as concise bullet points. Be faithful and specific. Output bullets only, in English."
        )
        partials.append(openrouter_chat(sys_p, "Transcript part:\n" + chunk, model, max_tokens=900))
    combined = "\n".join(partials)
    return openrouter_chat(
        FINAL_SYSTEM,
        ctx + "Below are notes extracted from consecutive parts of the video. Synthesize them "
        "into the final summary, merging duplicates:\n\n" + combined,
        model,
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


def send_telegram(text: str) -> bool:
    """Send to Telegram as plain text (no parse_mode, so odd characters can't break it)."""
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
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
    if suf == ".docx":
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if suf == ".md":
        return "text/markdown"
    if suf == ".txt":
        return "text/plain"
    return "application/octet-stream"


def send_telegram_document(path: Path, caption: str) -> bool:
    """Send a file via Bot API sendDocument. Caption is truncated to 1024 chars."""
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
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
    return ist_content_window(content_day)


def _digest_channel_dirs(save_root: Path, channel_urls: list[str] | None) -> list[Path]:
    if not save_root.is_dir():
        return []
    subdirs = [p for p in sorted(save_root.iterdir()) if p.is_dir()]
    if not channel_urls:
        return subdirs
    wanted_names = {sanitize_folder_name(channel_slug(u)) for u in channel_urls}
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
    return matched


def collect_digest_items(
    save_root: Path,
    days: int,
    channel_urls: list[str] | None,
    *,
    content_day: date | None = None,
) -> list[dict]:
    """On-disk per-video summaries in the lookback window.

    With `content_day`, include files whose YYYYMMDD prefix is that IST content day.
    Otherwise keep the legacy UTC rolling `--days` window.
    """
    ymd = content_day.strftime("%Y%m%d") if content_day is not None else None
    if content_day is not None:
        log(f"Digest IST content day: {content_day.isoformat()} (filename prefix {ymd})")
    else:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=days)
        log(
            f"Digest date cutoff: {cutoff.strftime('%Y-%m-%d %H:%M:%S')} UTC "
            f"(now {now.strftime('%Y-%m-%d %H:%M:%S')} UTC, last {days} days)"
        )
    items: list[dict] = []
    for folder in _digest_channel_dirs(save_root, channel_urls):
        for path in sorted(folder.glob("*.md")):
            if not path.is_file() or _DIGEST_FILE.match(path.name):
                continue
            dt = _date_prefix_from_name(path.name)
            if content_day is not None:
                if dt is None or dt.strftime("%Y%m%d") != ymd:
                    continue
            else:
                now = datetime.now(timezone.utc)
                cutoff = now - timedelta(days=days)
                if dt is None or not _in_window(dt, cutoff, used_timestamp=False):
                    continue
            vid = video_id_from_summary_file(path)
            if not vid:
                log(f"Digest skip (no video id): {path}")
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                log(f"Digest skip (unreadable {path}): {e}")
                continue
            body = extract_tldr_key_points(raw)
            if not body:
                log(f"Digest skip (no TL;DR/key points): {path}")
                continue
            items.append({
                "channel": author_from_summary_file(path) or folder.name,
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
            f"CHANNEL: {it['channel']}\n"
            f"TITLE: {it['title']}\n"
            f"URL: {it['url']}\n"
            f"ID: {it['video_id']}\n\n"
            f"{it['body']}"
        )
    return "\n\n====\n\n".join(parts)


def synthesize_digest(items: list[dict], model: str) -> str:
    notes = format_digest_notes(items)
    user_prefix = (
        "Below are already-written TL;DRs and key points from videos in today's window. "
        "Each block is tagged with channel, title, and URL/ID. Combine them into the daily digest.\n\n"
    )
    words = notes.split()
    if len(words) <= MAX_WORDS_SINGLE_PASS:
        return openrouter_chat(DIGEST_SYSTEM, user_prefix + notes, model, max_tokens=4000)

    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_words = 0
    for it in items:
        n = len(format_digest_notes([it]).split())
        if current and current_words + n > MAX_WORDS_SINGLE_PASS:
            chunks.append(current)
            current = []
            current_words = 0
        current.append(it)
        current_words += n
    if current:
        chunks.append(current)
    log(f"Digest notes are long - map-reduce over {len(chunks)} chunks.")
    partials = []
    for i, chunk in enumerate(chunks, 1):
        sys_p = (
            f"You are drafting part {i} of {len(chunks)} of a daily video digest. "
            "From THIS subset of notes only, write a short TL;DR and brief per-channel notes. "
            "Be faithful and specific. English only. Do not invent anything not in the notes."
        )
        partials.append(
            openrouter_chat(
                sys_p,
                user_prefix + format_digest_notes(chunk),
                model,
                max_tokens=2000,
            )
        )
    combined = "\n\n".join(
        f"--- Partial {i} ---\n{part}" for i, part in enumerate(partials, 1)
    )
    return openrouter_chat(
        DIGEST_SYSTEM,
        "Below are partial digests from consecutive subsets of today's video notes. "
        "Synthesize them into one final digest, merging duplicates, keeping channel sections "
        "distinct, and dropping nothing important:\n\n" + combined,
        model,
        max_tokens=4000,
    )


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
        heading_m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading_m:
            title = heading_m.group(2).strip()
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
    parsed = _parse_digest_markdown(text, source_name)
    channels = parsed["channels"]
    channel_names = [c["name"] for c in channels]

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
    text = md_path.read_text(encoding="utf-8")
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
        save_root, args.days, channel_urls, content_day=content_day
    )
    if not items:
        log("No on-disk summaries in the day window; digest not built.")
        return None
    channels = sorted({it["channel"] for it in items}, key=str.lower)
    log(
        f"Digest: {len(items)} video(s) from {len(channels)} channel(s): "
        + ", ".join(channels)
    )
    log(f"Synthesizing daily digest with {args.model} ...")
    body = synthesize_digest(items, args.model)
    if content_day is not None:
        ymd, ymd_dash = digest_stamps_for(content_day)
    else:
        ymd, ymd_dash = digest_today_stamps()
    text = f"# Daily digest {ymd_dash}\n\n{body.strip()}\n"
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
        help="Text file: one channel URL or @handle per line (# comments / blanks ignored)",
    )
    p.add_argument("--days", type=int, default=DEFAULT_LOOKBACK_DAYS,
                   help=f"For channel URLs: UTC rolling last N days (default: {DEFAULT_LOOKBACK_DAYS}). Ignored when --date / --ist-yesterday is set.")
    p.add_argument(
        "--ist-yesterday",
        action="store_true",
        help="Look back over the previous IST calendar day (midnight–midnight Asia/Kolkata) instead of UTC --days.",
    )
    p.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        default=None,
        help="IST content day to list/digest (overrides --days and --ist-yesterday).",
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
    p.add_argument("--model", default=OPENROUTER_MODEL, help=f"OpenRouter model id (default: {OPENROUTER_MODEL})")
    p.add_argument("--lang", default="en", help="Preferred caption language code (default: en)")
    p.add_argument("--no-telegram", action="store_true", help="Print to terminal instead of Telegram")
    p.add_argument("--save-dir", default="summaries", help="Root folder for per-channel .md copies (default: ./summaries)")
    p.add_argument("--whisper-model", default=None, help="Override the Groq Whisper model")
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
            "(or --date / --ist-yesterday IST content day). "
            "(with --channels FILE, only those channels; otherwise scan summaries/<Channel>/). "
            "Does not re-summarize videos."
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
        p.error("Provide a video/channel URL, --channels FILE, --digest, or --digest-docx")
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
    function refuses captions/Whisper/OpenRouter when duration is known to exceed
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

    transcript, source = fetch_transcript(
        video_id, args.lang, keep_audio=args.keep_audio
    )
    source_label = {
        "transcript-api": "captions",
        "yt-dlp": "yt-dlp-subs",
    }.get(source, source)

    word_count = len(transcript.split())
    log(f"Transcript ready via {source_label} ({word_count} words). Summarizing with {args.model} ...")
    summary = summarize(transcript, title, meta["author"], args.model)

    byline = f" - {meta['author']}" if meta["author"] else ""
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
        log("Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID). Printing instead:")
        safe_print("\n" + output)
    return saved


def _pause_before_captions(args: argparse.Namespace) -> None:
    """Sleep before the caption API in a channel batch (not only after OpenRouter)."""
    cap = getattr(args, "caption_delay", None)
    if cap is None:
        delay = max(0.0, float(getattr(args, "request_delay", 0.0) or 0.0))
    else:
        delay = max(0.0, float(cap))
    if delay <= 0:
        return
    log(f"Waiting {delay:g}s before caption fetch ...")
    time.sleep(delay)


def run_channel(
    args: argparse.Namespace,
    channel_url: str,
    *,
    defer_telegram: bool = False,
) -> tuple[int, int]:
    if args.days < 1:
        raise SummarizerError("--days must be >= 1")
    if args.max_minutes < 1:
        raise SummarizerError("--max-minutes must be >= 1")

    save_root = Path(args.save_dir)
    slug = channel_slug(channel_url)
    channel_dir = channel_dir_for(save_root, slug)
    channel_dir.mkdir(parents=True, exist_ok=True)
    log(f"Channel folder: {channel_dir}")
    migrate_legacy_summaries(save_root, channel_dir, slug)

    videos = list_recent_channel_videos(
        channel_url, args.days, window=content_window_from_args(args)
    )
    if not videos:
        log("Nothing to summarize.")
        return 0, 0

    ok, skipped, skipped_too_long, failed = 0, 0, 0, 0
    saved_paths: list[Path] = []
    for i, video in enumerate(videos, 1):
        log(f"[{i}/{len(videos)}] {video['id']}  {video['title']}")
        already = maybe_skip_video(video["id"], video["title"], channel_dir, save_root)
        if already is not None:
            skipped += 1
            saved_paths.append(already)
            continue
        dur, reason = skip_too_long_reason(
            video["id"], video.get("duration"), args.max_minutes, video["title"]
        )
        if reason:
            skipped_too_long += 1
            log(f"SKIP {video['id']}: {reason}")
            continue
        # Pace YouTube timedtext *before* the caption API (listing just hit YouTube).
        _pause_before_captions(args)
        try:
            saved_paths.append(
                process_video(
                    video["id"],
                    args,
                    channel_dir=channel_dir,
                    title_hint=video["title"],
                    upload_dt=video.get("dt"),
                    duration_s=dur,
                    notify_telegram=not defer_telegram,
                )
            )
            ok += 1
        except RateLimitError as e:
            failed += 1
            log(f"SKIP rate-limit {video['id']}: {e}")
        except SummarizerError as e:
            failed += 1
            log(f"FAILED {video['id']}: {e}")
            append_runtime_error(
                "yt_summarize",
                f"{video['id']}: {e}",
                traceback.format_exc(),
            )
        except Exception as e:
            failed += 1
            log(f"FAILED {video['id']}: {type(e).__name__}: {e}")
            append_runtime_error(
                "yt_summarize",
                f"{video['id']}: {type(e).__name__}: {e}",
                traceback.format_exc(),
            )

    log(
        f"Channel run complete: {ok} summarized, {skipped} skipped (already saved), "
        f"{skipped_too_long} skipped (too long), {failed} failed, {len(videos)} matched."
    )
    for path in saved_paths:
        log(f"  saved {path}")
    return (1 if failed and ok == 0 and skipped == 0 else 0), ok


def run_channels_file(args: argparse.Namespace, *, auto_digest: bool | None = None) -> tuple[int, int]:
    channels = parse_channels_file(Path(args.channels))
    log(f"{len(channels)} channel(s) from {args.channels}")
    worst = 0
    newly = 0
    for i, ch in enumerate(channels):
        if i > 0:
            delay = max(0.0, float(args.channel_delay))
            if delay > 0:
                log(f"Waiting {delay:g}s before next channel ...")
                time.sleep(delay)
        log(f"=== Channel {i + 1}/{len(channels)}: {ch} ===")
        rc, n = run_channel(args, ch, defer_telegram=True)
        newly += n
        if rc != 0:
            worst = rc
    if auto_digest is None:
        auto_digest = not bool(getattr(args, "no_auto_digest", False))
    if newly >= 1 and auto_digest:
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
    if args.whisper_model:
        global GROQ_WHISPER_MODEL
        GROQ_WHISPER_MODEL = args.whisper_model.strip()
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
    if is_channel_target(args.url):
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
