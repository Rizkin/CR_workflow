"""LLM token usage accumulator, CSV upsert, and IST calendar helpers.

One CSV row per IST *content* day (the calendar day covered by a 7:00 a.m. IST run,
i.e. yesterday IST). A second run on the same content day ADDS tokens into that row.

CSV columns stay: date,prompt_tokens,completion_tokens,total_tokens,usd_est,model.

- OpenRouter: usage.prompt_tokens / usage.completion_tokens; USD = tokens ×
  the list price for that model slug (see MODEL_PRICES). Unknown slugs fall
  back to OPENROUTER_PRICE_IN_PER_M / OPENROUTER_PRICE_OUT_PER_M (Haiku 5.5).
- Ollama: prompt_eval_count / eval_count; usd_est delta is 0 (local).
- Free OpenRouter slugs (`:free`, `openrouter/free`) record $0.
Whisper (local / Groq / OpenRouter STT) and local Forge images are not logged.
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

# How many IST calendar days a listing/digest window covers, ending with the content day.
# 1 means the 7:00 a.m. run reaches back to midnight one day before this morning's midnight.
DEFAULT_LOOKBACK_DAYS = 1

# Fallback list prices (USD per 1M tokens) for unknown OpenRouter slugs — Haiku 5.5.
# https://openrouter.ai/anthropic/claude-haiku-5.5
DEFAULT_PRICE_IN_PER_M = 0.10
DEFAULT_PRICE_OUT_PER_M = 0.50

# Known OpenRouter list prices (USD per 1M tokens), October 2026.
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    "anthropic/claude-haiku-4.5": (0.10, 0.50),
    "qwen/qwen3.5-flash-02-23": (0.065, 0.26),
    "z-ai/glm-4.7-flash": (0.06, 0.40),
    "qwen/qwen3-32b": (0.08, 0.28),
    "deepseek/deepseek-v4.1-flash": (0.15, 0.60),
    "moonshotai/kimi-k3": (0.446, 14.90),
    "moonshotai/kimi-k2.5": (0.49, 2.50),
    "openrouter/free": (0.0, 0.0),
}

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
_billable_prompt = 0
_billable_completion = 0
_billable_usd = 0.0
_models: list[str] = []


def prices_per_million() -> tuple[float, float]:
    """Env overrides, else Haiku 5.5 list — used only for unknown model slugs."""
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


def prices_for_model(model: str = "") -> tuple[float, float]:
    """USD per 1M prompt / completion for a model slug."""
    slug = (model or "").strip()
    if not slug:
        return prices_per_million()
    if slug.endswith(":free") or slug == "openrouter/free":
        return 0.0, 0.0
    if slug in MODEL_PRICES:
        return MODEL_PRICES[slug]
    return prices_per_million()


def usd_est(prompt_tokens: int, completion_tokens: int, model: str = "") -> float:
    pin, pout = prices_for_model(model) if (model or "").strip() else prices_per_million()
    return (prompt_tokens / 1_000_000.0) * pin + (completion_tokens / 1_000_000.0) * pout


def as_ist(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def ist_now(when: datetime | None = None) -> datetime:
    return as_ist(when or datetime.now(timezone.utc))


def parse_iso_date(value: str) -> date:
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def _lookback(lookback_days: int | None) -> int:
    if lookback_days is None:
        return DEFAULT_LOOKBACK_DAYS
    return max(1, int(lookback_days))


def ist_content_window(
    content_day: date,
    lookback_days: int | None = None,
) -> tuple[datetime, datetime]:
    """Midnight–midnight Asia/Kolkata [start, end) ending at the end of `content_day`.

    The window spans `lookback_days` IST calendar days (default DEFAULT_LOOKBACK_DAYS),
    so content day 25 Aug with 1 day covers 25 Aug 00:00 ≤ t < 26 Aug 00:00 IST.
    """
    end = datetime(content_day.year, content_day.month, content_day.day, tzinfo=IST)
    end += timedelta(days=1)
    return end - timedelta(days=_lookback(lookback_days)), end


def ist_content_days(content_day: date, lookback_days: int | None = None) -> list[date]:
    """IST calendar days covered by `ist_content_window`, oldest first."""
    days = _lookback(lookback_days)
    return [content_day - timedelta(days=n) for n in range(days - 1, -1, -1)]


def ist_yesterday_window(
    when: datetime | None = None,
    lookback_days: int | None = None,
) -> tuple[datetime, datetime, date]:
    """Lookback window ending at IST midnight of `when`'s day (default: now).

    A 7:00 a.m. IST run on 26 Aug with the 1-day default covers videos published
    25 Aug 00:00 ≤ t < 26 Aug 00:00 Asia/Kolkata. The content day (filenames, CSV)
    stays the previous IST calendar day, 2026-08-25.
    """
    now = ist_now(when)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    content_day = (today_start - timedelta(days=1)).date()
    start = today_start - timedelta(days=_lookback(lookback_days))
    return start, today_start, content_day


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
    global _prompt, _completion, _billable_prompt, _billable_completion, _billable_usd, _models
    _prompt = 0
    _completion = 0
    _billable_prompt = 0
    _billable_completion = 0
    _billable_usd = 0.0
    _models = []


def current_usage() -> tuple[int, int, str]:
    return _prompt, _completion, "; ".join(_models)


def parse_usage_counts(data: dict, backend: str = "") -> tuple[int, int]:
    """Return (prompt, completion) from an Ollama or OpenRouter JSON body."""
    if not isinstance(data, dict):
        return 0, 0
    kind = (backend or "").strip().lower()
    if kind == "openrouter":
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return 0, 0
        try:
            prompt = int(usage.get("prompt_tokens") or 0)
            completion = int(usage.get("completion_tokens") or 0)
        except (TypeError, ValueError):
            return 0, 0
        return max(0, prompt), max(0, completion)
    if kind == "ollama" or "prompt_eval_count" in data or "eval_count" in data:
        try:
            prompt = int(data.get("prompt_eval_count") or 0)
            completion = int(data.get("eval_count") or 0)
        except (TypeError, ValueError):
            return 0, 0
        return max(0, prompt), max(0, completion)
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0, 0
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return 0, 0
    return max(0, prompt), max(0, completion)


def record_llm_usage(data: dict, model: str = "", *, backend: str = "") -> None:
    """Accumulate prompt/completion tokens. Ollama counts toward totals but not USD."""
    global _prompt, _completion, _billable_prompt, _billable_completion, _billable_usd
    kind = (backend or "").strip().lower()
    if not kind:
        if isinstance(data, dict) and ("prompt_eval_count" in data or "eval_count" in data):
            kind = "ollama"
        else:
            kind = "openrouter"
    prompt, completion = parse_usage_counts(data, kind)
    if prompt == 0 and completion == 0:
        return
    _prompt += prompt
    _completion += completion
    m = (model or "").strip()
    if kind != "ollama":
        _billable_prompt += prompt
        _billable_completion += completion
        _billable_usd += usd_est(prompt, completion, model=m)
    if m and m not in _models:
        _models.append(m)


def record_openrouter_usage(data: dict, model: str = "") -> None:
    """Add usage.prompt_tokens / usage.completion_tokens from an OpenRouter JSON body."""
    record_llm_usage(data, model=model, backend="openrouter")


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
    usd_delta: float | None = None,
) -> dict[str, str]:
    """Add tokens into the row for `date_iso` (create if missing).

    If `usd_delta` is None, recompute usd_est from the row's total tokens (legacy /
    OpenRouter-only). If set, add that USD amount (0 for local Ollama).
    """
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
    if usd_delta is None:
        found["usd_est"] = f"{usd_est(prompt, completion):.6f}"
    else:
        try:
            prev = float(found.get("usd_est") or 0)
        except (TypeError, ValueError):
            prev = 0.0
        found["usd_est"] = f"{max(0.0, prev + float(usd_delta)):.6f}"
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
    """Upsert in-process LLM totals into token_usage.csv (0 is still a write)."""
    prompt, completion, model = current_usage()
    return upsert_token_row(
        csv_path or DEFAULT_CSV_PATH,
        date_iso=content_day.isoformat(),
        prompt_delta=prompt,
        completion_delta=completion,
        model=model,
        usd_delta=_billable_usd,
    )
