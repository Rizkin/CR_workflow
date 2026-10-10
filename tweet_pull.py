#!/usr/bin/env python3
"""Pull in-window originals + quote tweets and write one combined X desk summary.

Standalone:

    .\\.venv\\Scripts\\python.exe tweet_pull.py
    .\\.venv\\Scripts\\python.exe tweet_pull.py --date 2026-09-11

`daily_run.py` calls `run_for_content_day` after the YouTube channel pass and
before the digest. After summarize, a thin hook writes `YYYYMMDD_brief.md`
and `YYYYMMDD_review.md` via `tweet_postprocess` (Ollama classify +
deterministic assemble). Missing `TWITTERAPI_IO_KEY` fails the job. Per-handle
HTTP 401/429 backs off and continues other handles. Zero kept tweets skips
the file. An existing `YYYYMMDD_tweets.md` is not rewritten.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import requests
from dotenv import load_dotenv

from error_log import redact
from llm_client import chat as llm_chat, default_model as llm_default_model
from token_usage import (
    DEFAULT_LOOKBACK_DAYS,
    in_ist_window,
    ist_content_window,
    ist_yesterday_window,
    parse_iso_date,
)

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
load_dotenv(ROOT / ".env")

TWEETS_FILE = ROOT / "tweets.txt"
LAST_TWEETS_URL = "https://api.twitterapi.io/twitter/user/last_tweets"
X_DESK_NAME = "X desk"
TWEETS_FILE_SUFFIX = "_tweets.md"
MAX_PER_HANDLE = 20
# Free twitterapi.io QPS is ~0.2 — at least 5s between requests.
HANDLE_DELAY_SECONDS = 5.0
PAGE_DELAY_SECONDS = 5.0
REQUEST_TIMEOUT = 30
MAX_PAGES_PER_HANDLE = 15
BACKOFF_SECONDS = 15.0
KEEP_KINDS = frozenset({"original", "quote"})

# Compact batch prompt for qwen3.5:2b. Same four-section contract as video
# summaries so extract_tldr_key_points / digest ingest stay unchanged.
TWEET_SYSTEM = (
    "You write one summary of a batch of short posts from X (Twitter). English only. "
    "Use only these posts.\n"
    "\n"
    "OUTPUT EXACTLY THIS SHAPE. No title, no preamble, no extra sections.\n"
    "\n"
    "TL;DR: <2-3 sentences: themes and concrete claims across the posts.>\n"
    "Key points:\n"
    "- <one idea, attributed to @handle>\n"
    "- <one idea, attributed to @handle>\n"
    "Tags: <lowercase hyphenated topics, comma-separated>\n"
    "Entities: <names of people, companies, tickers, products, places, comma-separated>\n"
    "\n"
    "EXAMPLE OF A CORRECT OUTPUT (format only — never copy its names, numbers, dates, or claims)\n"
    "\n"
    "TL;DR: Two accounts describe a queue of laden tankers at a Red Sea chokepoint. "
    "One desk says war-risk premiums stay elevated until escorts resume.\n"
    "Key points:\n"
    "- @TankerDesk says 18 laden VLCCs are waiting at Bab el-Mandeb.\n"
    "- @RouteWatch says average transit delays hit 12 days and calls the backlog sticky.\n"
    "- @HullNotes quotes @CapeDesk: more cargo is routing via the Cape of Good Hope.\n"
    "Tags: shipping, red-sea, insurance, tanker-routes\n"
    "Entities: Bab el-Mandeb, Cape of Good Hope\n"
    "\n"
    "BULLETS\n"
    "- One idea per bullet, 1-2 sentences.\n"
    "- Attribute every bullet to the posting @handle. For a quote tweet, say "
    "\"@handle quotes @other: ...\".\n"
    "- Copy numbers, dates, tickers and names exactly as written. Do not round, "
    "convert or correct.\n"
    "- Keep hedges: might, expects, roughly.\n"
    "- If a word or number is missing, leave it out. Never guess a name or a number.\n"
    "- Merge duplicate claims. One post may become more than one bullet if it "
    "has distinct claims.\n"
    "\n"
    "DELETE. Never a bullet, tag or entity:\n"
    "follow-for-more, like-and-RT asks, giveaways, referral codes, \"link in bio\".\n"
    "\n"
    "TAGS\n"
    "Subject matter discussed at length. Lowercase, hyphens for multi-word, singular. "
    "No sentiment. No meta words: tweet, thread, summary, news.\n"
    "\n"
    "ENTITIES\n"
    "Copy names exactly as they appear. Do not expand tickers or abbreviations. "
    "A topic like \"gold\" or \"inflation\" is a tag, not an entity. If there are "
    "no named entities, write the single word: none\n"
    "\n"
    "If the notes are empty, still use the template, then add one final line:\n"
    "NOTE: no posts\n"
    "\n"
    "Stop after Entities."
)

_HANDLE_IN_URL = re.compile(
    r"(?:https?://)?(?:www\.)?(?:x\.com|twitter\.com)/@?([A-Za-z0-9_]+)",
    re.I,
)
_BARE_HANDLE = re.compile(r"@?([A-Za-z0-9_]+)$")


class TweetPullError(Exception):
    """Job-level tweet-pull failure (missing key, empty list file)."""


class HandleHttpError(Exception):
    """One-handle HTTP failure; caller may continue other handles."""

    def __init__(self, handle: str, status: int, detail: str = "") -> None:
        self.handle = handle
        self.status = status
        self.detail = detail
        super().__init__(f"{handle} HTTP {status}")


def log(msg: str) -> None:
    text = redact(str(msg))
    try:
        print(f"[tweet-pull] {text}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[tweet-pull] {fallback}", flush=True)


def api_key() -> str:
    key = (os.getenv("TWITTERAPI_IO_KEY") or "").strip()
    if not key:
        raise TweetPullError(
            "TWITTERAPI_IO_KEY is missing; set it in .env (never commit the value)"
        )
    return key


def is_tweets_summary_file(path: Path) -> bool:
    return path.name.endswith(TWEETS_FILE_SUFFIX)


def tweets_output_path(save_root: Path, content_day: date) -> Path:
    ymd = content_day.strftime("%Y%m%d")
    return Path(save_root) / X_DESK_NAME / f"{ymd}{TWEETS_FILE_SUFFIX}"


def parse_handle_line(raw: str) -> str | None:
    """Return a bare userName, or None for a blank / comment line."""
    line = (raw or "").strip()
    if not line or line.startswith("#"):
        return None
    m = _HANDLE_IN_URL.search(line)
    if m:
        return m.group(1)
    m = _BARE_HANDLE.fullmatch(line)
    if m:
        return m.group(1)
    raise TweetPullError(f"Could not parse X handle from: {line!r}")


def parse_tweets_file(path: Path) -> list[str]:
    if not path.is_file():
        raise TweetPullError(f"Tweets file not found: {path}")
    handles: list[str] = []
    seen: set[str] = set()
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        handle = parse_handle_line(raw)
        if handle is None:
            continue
        key = handle.lower()
        if key in seen:
            continue
        seen.add(key)
        handles.append(handle)
    if not handles:
        raise TweetPullError(f"No handles listed in {path}")
    return handles


def parse_created_at(raw: str) -> datetime | None:
    """Parse twitterapi.io createdAt (`Tue Dec 10 07:00:30 +0000 2024`)."""
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return dt


def tweet_id(tweet: dict) -> str:
    if not isinstance(tweet, dict):
        return ""
    for key in ("id", "id_str", "tweet_id"):
        val = tweet.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def classify_tweet(tweet: dict) -> str:
    """original | quote | reply | retweet."""
    if not isinstance(tweet, dict):
        return "original"
    if tweet.get("isReply") is True:
        return "reply"
    if tweet.get("inReplyToId") or tweet.get("inReplyToUsername"):
        return "reply"
    rt = tweet.get("retweeted_tweet")
    if rt:
        return "retweet"
    text = (tweet.get("text") or "").lstrip()
    if text.startswith("RT @"):
        return "retweet"
    if tweet.get("quoted_tweet"):
        return "quote"
    return "original"


def tweets_from_payload(payload: Any) -> list[dict]:
    """Handle `tweets`, `data.tweets`, or `data` as a list."""
    if isinstance(payload, list):
        return [t for t in payload if isinstance(t, dict)]
    if not isinstance(payload, dict):
        return []
    tweets = payload.get("tweets")
    if isinstance(tweets, list):
        return [t for t in tweets if isinstance(t, dict)]
    data = payload.get("data")
    if isinstance(data, list):
        return [t for t in data if isinstance(t, dict)]
    if isinstance(data, dict):
        inner = data.get("tweets")
        if isinstance(inner, list):
            return [t for t in inner if isinstance(t, dict)]
    return []


def next_page_cursor(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, dict):
        candidates.append(data)
    has_next = None
    cursor = None
    for block in candidates:
        if has_next is None and "has_next_page" in block:
            has_next = block.get("has_next_page")
        if cursor is None:
            cursor = block.get("next_cursor")
    if has_next is False:
        return None
    if cursor in (None, "", 0, "0"):
        return None
    return str(cursor)


def _quoted_text(tweet: dict) -> str:
    quoted = tweet.get("quoted_tweet")
    if not isinstance(quoted, dict):
        return ""
    qtext = (quoted.get("text") or "").strip()
    if not qtext:
        return ""
    author = quoted.get("author")
    qhandle = ""
    if isinstance(author, dict):
        qhandle = (author.get("userName") or author.get("screen_name") or "").strip()
    if qhandle:
        return f"Quoted @{qhandle}: {qtext}"
    return f"Quoted: {qtext}"


def tweet_text_for_notes(tweet: dict) -> str:
    """Plain text only: no engagement counts, no expanded URLs, no media alt."""
    text = (tweet.get("text") or "").strip()
    quoted = _quoted_text(tweet)
    if text and quoted:
        return f"{text}\n{quoted}"
    return text or quoted


def format_notes_blob(items: list[dict]) -> str:
    parts: list[str] = []
    for it in items:
        handle = it.get("handle") or "unknown"
        text = (it.get("text") or "").strip()
        if not text:
            continue
        kind = it.get("kind") or "original"
        header = f"@{handle}"
        if kind == "quote":
            header = f"@{handle} (quote)"
        parts.append(f"{header}\n{text}")
    return "\n\n".join(parts)


def select_from_page(
    tweets: list[dict],
    *,
    handle: str,
    start: datetime,
    end: datetime,
    seen_ids: set[str],
    kept: list[dict],
    cap: int = MAX_PER_HANDLE,
) -> tuple[bool, bool]:
    """Filter one last_tweets page. Returns (hit_cap, hit_too_old)."""
    hit_too_old = False
    hit_cap = False
    for tweet in tweets:
        tid = tweet_id(tweet)
        if tid and tid in seen_ids:
            continue
        if tid:
            seen_ids.add(tid)
        created = parse_created_at(str(tweet.get("createdAt") or tweet.get("created_at") or ""))
        if created is None:
            continue
        status = in_ist_window(created, start, end)
        if status == "too_old":
            hit_too_old = True
            continue
        if status == "too_new":
            continue
        kind = classify_tweet(tweet)
        if kind not in KEEP_KINDS:
            continue
        text = tweet_text_for_notes(tweet)
        if not text:
            continue
        kept.append(
            {
                "id": tid,
                "handle": handle,
                "kind": kind,
                "text": text,
                "created_at": created,
            }
        )
        if len(kept) >= cap:
            hit_cap = True
            break
    return hit_cap, hit_too_old


def fetch_last_tweets_page(
    handle: str,
    *,
    cursor: str | None = None,
    session: requests.Session | None = None,
    timeout: float = REQUEST_TIMEOUT,
) -> dict:
    key = api_key()
    params: dict[str, str] = {
        "userName": handle,
        "includeReplies": "false",
    }
    if cursor:
        params["cursor"] = cursor
    headers = {"X-API-Key": key}
    http = session or requests
    try:
        resp = http.get(
            LAST_TWEETS_URL,
            headers=headers,
            params=params,
            timeout=timeout,
        )
    except requests.RequestException as e:
        raise HandleHttpError(handle, 0, f"{type(e).__name__}") from e
    if resp.status_code in (401, 429) or resp.status_code >= 400:
        raise HandleHttpError(handle, resp.status_code, f"HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as e:
        raise HandleHttpError(handle, resp.status_code, "invalid JSON") from e
    if not isinstance(payload, dict):
        return {"tweets": tweets_from_payload(payload)}
    return payload


def collect_handle_tweets(
    handle: str,
    start: datetime,
    end: datetime,
    *,
    cap: int = MAX_PER_HANDLE,
    page_delay: float = PAGE_DELAY_SECONDS,
    fetch_page: Callable[..., dict] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict]:
    """Page last_tweets until 20 in-window originals+quotes or pages fall before the window."""
    getter = fetch_page or fetch_last_tweets_page
    kept: list[dict] = []
    seen: set[str] = set()
    cursor: str | None = None
    for page_i in range(MAX_PAGES_PER_HANDLE):
        if page_i > 0 and page_delay > 0:
            sleep_fn(page_delay)
        payload = getter(handle, cursor=cursor)
        page = tweets_from_payload(payload)
        if not page:
            break
        hit_cap, hit_too_old = select_from_page(
            page,
            handle=handle,
            start=start,
            end=end,
            seen_ids=seen,
            kept=kept,
            cap=cap,
        )
        if hit_cap or hit_too_old:
            break
        cursor = next_page_cursor(payload)
        if not cursor:
            break
    return kept


def summarize_tweets(notes: str, model: str) -> str:
    user = (
        "Below are today's in-window original posts and quote tweets, grouped by "
        "@handle. Text only. Summarize them in the required template.\n\n"
        + notes
    )
    raw = llm_chat(TWEET_SYSTEM, user, model, max_tokens=900)
    # Same number/entity provenance as video summaries. The few-shot is format-only;
    # names and figures that are not in `notes` are dropped before the digest sees them.
    from postprocess import repair_summary

    return repair_summary(raw, notes, 12)


def _backoff_seconds(err: HandleHttpError) -> float:
    if err.status == 429:
        return BACKOFF_SECONDS
    if err.status == 401:
        return 1.0
    return 0.0


def collect_all_handles(
    handles: list[str],
    start: datetime,
    end: datetime,
    *,
    cap: int = MAX_PER_HANDLE,
    handle_delay: float = HANDLE_DELAY_SECONDS,
    page_delay: float = PAGE_DELAY_SECONDS,
    fetch_page: Callable[..., dict] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict]:
    combined: list[dict] = []
    seen_ids: set[str] = set()
    for i, handle in enumerate(handles):
        if i > 0 and handle_delay > 0:
            sleep_fn(handle_delay)
        try:
            batch = collect_handle_tweets(
                handle,
                start,
                end,
                cap=cap,
                page_delay=page_delay,
                fetch_page=fetch_page,
                sleep_fn=sleep_fn,
            )
        except HandleHttpError as e:
            wait = _backoff_seconds(e)
            log(
                f"{e.handle}: HTTP {e.status}; "
                f"{'backoff then ' if wait else ''}continuing other handles"
            )
            if wait > 0:
                sleep_fn(wait)
            continue
        except requests.RequestException as e:
            log(f"{handle}: {type(e).__name__}; continuing other handles")
            continue
        log(f"{handle}: kept {len(batch)} original/quote tweet(s) in window")
        for item in batch:
            tid = item.get("id") or ""
            if tid and tid in seen_ids:
                continue
            if tid:
                seen_ids.add(tid)
            combined.append(item)
    combined.sort(
        key=lambda it: (
            str(it.get("handle") or "").lower(),
            it.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        )
    )
    return combined


def write_x_desk_file(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Leading source line is stripped by extract_tldr_key_points.
    text = f"(summary via twitterapi.io)\n\n{body.strip()}\n"
    path.write_text(text, encoding="utf-8")
    return path


def maybe_postprocess_tweets(tweets_path: Path, *, force: bool = False) -> None:
    """Thin classify+assemble hook. Failures are logged; they do not fail the pull."""
    try:
        from tweet_postprocess import output_paths, process_tweets_file
    except Exception as e:
        log(f"X desk postprocess import failed: {e}")
        return
    brief, review = output_paths(tweets_path)
    if not force and brief.is_file() and review.is_file():
        log(f"SKIP already written {brief.name}")
        return
    try:
        brief_path, review_path = process_tweets_file(tweets_path)
        log(f"Wrote {brief_path}")
        log(f"Wrote {review_path}")
    except Exception as e:
        log(f"X desk postprocess failed: {e}")


def run_for_content_day(
    content_day: date,
    *,
    save_dir: Path,
    tweets_file: Path | None = None,
    model: str | None = None,
    lookback_days: int | None = None,
    handle_delay: float = HANDLE_DELAY_SECONDS,
    page_delay: float = PAGE_DELAY_SECONDS,
    fetch_page: Callable[..., dict] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    summarize_fn: Callable[[str, str], str] | None = None,
    postprocess: bool = True,
) -> Path | None:
    """Fetch + summarize one IST content day. None if skipped (empty or already written).

    Raises TweetPullError when the API key is missing or the list file is unusable.
    """
    api_key()
    out = tweets_output_path(save_dir, content_day)
    if out.is_file():
        log(f"SKIP already written {out}")
        if postprocess:
            maybe_postprocess_tweets(out, force=False)
        return out
    handles = parse_tweets_file(tweets_file or TWEETS_FILE)
    start, end = ist_content_window(content_day, lookback_days)
    log(
        f"X desk {content_day.isoformat()} IST | "
        f"{len(handles)} handle(s) | "
        f"{start.strftime('%Y-%m-%d %H:%M')} <= t < {end.strftime('%Y-%m-%d %H:%M')} IST"
    )
    items = collect_all_handles(
        handles,
        start,
        end,
        handle_delay=handle_delay,
        page_delay=page_delay,
        fetch_page=fetch_page,
        sleep_fn=sleep_fn,
    )
    if not items:
        log("No in-window originals/quotes; skipping X desk file")
        return None
    notes = format_notes_blob(items)
    if not notes.strip():
        log("No tweet text after filter; skipping X desk file")
        return None
    used_model = model or llm_default_model()
    log(f"Summarizing {len(items)} tweet(s) with {used_model} ...")
    writer = summarize_fn or summarize_tweets
    body = writer(notes, used_model)
    write_x_desk_file(out, body)
    log(f"Wrote {out}")
    if postprocess:
        maybe_postprocess_tweets(out, force=True)
    return out


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Pull originals + quote tweets for one IST content day into summaries/X desk/."
    )
    p.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        default=None,
        help="IST content day (default: previous IST calendar day).",
    )
    p.add_argument(
        "--tweets",
        metavar="FILE",
        default=str(TWEETS_FILE),
        help="Handle list (default: tweets.txt).",
    )
    p.add_argument(
        "--save-dir",
        default=str(ROOT / "summaries"),
        help="Root summaries folder (default: ./summaries).",
    )
    p.add_argument(
        "--model",
        default=None,
        help="Ollama / OpenRouter model (default: LLM default, qwen3.5:2b).",
    )
    p.add_argument(
        "--days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
        help=f"IST lookback days (default: {DEFAULT_LOOKBACK_DAYS}).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.date:
        try:
            content_day = parse_iso_date(args.date)
        except ValueError:
            print("ERROR: --date must be YYYY-MM-DD", file=sys.stderr)
            return 2
    else:
        content_day = ist_yesterday_window()[2]
    try:
        run_for_content_day(
            content_day,
            save_dir=Path(args.save_dir),
            tweets_file=Path(args.tweets),
            model=args.model,
            lookback_days=args.days,
        )
    except TweetPullError as e:
        log(f"ERROR: {e}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
