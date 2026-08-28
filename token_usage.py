"""OpenRouter token usage accumulator, CSV upsert, and IST calendar helpers.

One CSV row per IST *content* day (the calendar day covered by a 7:00 a.m. IST run,
i.e. yesterday IST). A second run on the same content day ADDS tokens into that row.

USD estimate = tokens × OpenRouter list price for OPENROUTER_MODEL.
Default anthropic/claude-haiku-4.5 (verified Aug 2026 against OpenRouter listings):
  $1 per million input tokens, $5 per million output tokens.
Override with OPENROUTER_PRICE_IN_PER_M / OPENROUTER_PRICE_OUT_PER_M so prices can
be updated without code changes. Groq Whisper usage is not logged.
"""

from __future__ import annotations

import csv
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # Windows CPython often lacks IANA tzdata. IST has no DST, so UTC+05:30 is exact.
    IST = timezone(timedelta(hours=5, minutes=30), name="IST")

# OpenRouter list prices (USD per 1M tokens) for anthropic/claude-haiku-4.5 as of Aug 2026.
# https://openrouter.ai/models — update via env if the listing changes.
DEFAULT_PRICE_IN_PER_M = 1.0
DEFAULT_PRICE_OUT_PER_M = 5.0

CSV_COLUMNS = [
    "date",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "usd_est",
    "model",
]

ROOT = Path(__file__).resolve().parent
DEFAULT_CSV_PATH = ROOT / "token_usage.csv"

_prompt = 0
_completion = 0
_models: list[str] = []


def prices_per_million() -> tuple[float, float]:
    """Current USD per 1M prompt / completion tokens (env overrides, else Haiku 4.5 list)."""
    return (
        _env_float("OPENROUTER_PRICE_IN_PER_M", DEFAULT_PRICE_IN_PER_M),
        _env_float("OPENROUTER_PRICE_OUT_PER_M", DEFAULT_PRICE_OUT_PER_M),
    )


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def usd_est(prompt_tokens: int, completion_tokens: int) -> float:
    pin, pout = prices_per_million()
    return (prompt_tokens / 1_000_000.0) * pin + (completion_tokens / 1_000_000.0) * pout


def as_ist(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def ist_now(when: datetime | None = None) -> datetime:
    return as_ist(when or datetime.now(timezone.utc))


def parse_iso_date(value: str) -> date:
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def ist_content_window(content_day: date) -> tuple[datetime, datetime]:
    """Midnight–midnight Asia/Kolkata for one IST calendar day: [start, end)."""
    start = datetime(content_day.year, content_day.month, content_day.day, tzinfo=IST)
    return start, start + timedelta(days=1)


def ist_yesterday_window(when: datetime | None = None) -> tuple[datetime, datetime, date]:
    """Previous IST calendar day relative to `when` (default: now).

    A 7:00 a.m. IST run on 26 Aug covers videos published
    25 Aug 00:00 ≤ t < 26 Aug 00:00 Asia/Kolkata. Filenames and CSV use 2026-08-25.
    """
    now = ist_now(when)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today_start - timedelta(days=1)
    return start, today_start, start.date()


def ist_morning_log_stamp(when: datetime | None = None) -> str:
    """Run-morning IST date for log filenames (the 7:00 a.m. calendar day)."""
    return ist_now(when).strftime("%Y%m%d")


def in_ist_window(dt: datetime, start: datetime, end: datetime) -> str:
    """Return 'in', 'too_new', or 'too_old' after converting all instants to IST."""
    local = as_ist(dt)
    start_i = as_ist(start)
    end_i = as_ist(end)
    if local >= end_i:
        return "too_new"
    if local >= start_i:
        return "in"
    return "too_old"


def reset_usage() -> None:
    global _prompt, _completion, _models
    _prompt = 0
    _completion = 0
    _models = []


def current_usage() -> tuple[int, int, str]:
    return _prompt, _completion, "; ".join(_models)


def record_openrouter_usage(data: dict, model: str = "") -> None:
    """Add usage.prompt_tokens / usage.completion_tokens from an OpenRouter JSON body."""
    global _prompt, _completion
    if not isinstance(data, dict):
        return
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return
    if prompt < 0:
        prompt = 0
    if completion < 0:
        completion = 0
    _prompt += prompt
    _completion += completion
    m = (model or "").strip()
    if m and m not in _models:
        _models.append(m)


def _merge_models(existing: str, incoming: str) -> str:
    seen: list[str] = []
    for part in (*(existing or "").split(";"), incoming):
        name = part.strip()
        if name and name not in seen:
            seen.append(name)
    return "; ".join(seen)


def read_token_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return [dict(row) for row in reader]


def upsert_token_row(
    path: Path,
    *,
    date_iso: str,
    prompt_delta: int,
    completion_delta: int,
    model: str = "",
) -> dict[str, str]:
    """Add tokens into the row for `date_iso` (create if missing). Recompute usd_est."""
    path = Path(path)
    rows = read_token_rows(path)
    found: dict[str, str] | None = None
    for row in rows:
        if (row.get("date") or "").strip() == date_iso:
            found = row
            break
    if found is None:
        found = {
            "date": date_iso,
            "prompt_tokens": "0",
            "completion_tokens": "0",
            "total_tokens": "0",
            "usd_est": "0.000000",
            "model": "",
        }
        rows.append(found)
    prompt = int(found.get("prompt_tokens") or 0) + int(prompt_delta)
    completion = int(found.get("completion_tokens") or 0) + int(completion_delta)
    if prompt < 0:
        prompt = 0
    if completion < 0:
        completion = 0
    found["date"] = date_iso
    found["prompt_tokens"] = str(prompt)
    found["completion_tokens"] = str(completion)
    found["total_tokens"] = str(prompt + completion)
    found["usd_est"] = f"{usd_est(prompt, completion):.6f}"
    found["model"] = _merge_models(found.get("model") or "", model)
    rows.sort(key=lambda r: r.get("date") or "")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in CSV_COLUMNS})
    return {k: found.get(k, "") for k in CSV_COLUMNS}


def flush_usage_to_csv(
    content_day: date,
    csv_path: Path | None = None,
) -> dict[str, str]:
    """Upsert the in-process OpenRouter totals into token_usage.csv (0 is still a write)."""
    prompt, completion, model = current_usage()
    return upsert_token_row(
        csv_path or DEFAULT_CSV_PATH,
        date_iso=content_day.isoformat(),
        prompt_delta=prompt,
        completion_delta=completion,
        model=model,
    )
