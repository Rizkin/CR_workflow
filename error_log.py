"""Runtime error log + ERROR_LOG.md stubs (no secrets).

Who writes
----------
Scripts append:
  - logs/errors.log          append-only exceptions / send failures / LLM hard fails
  - docs/ERROR_LOG.md        short "open stub" on job-level failure

Full RCA paragraphs are written by humans (or this chat) when debugging.
If a later daily_run exits 0 while the latest daily_run stub is still open,
scripts append a **recovered** note. That is recovery of the *job*, not a
proven root-cause writeup.

Recovery rule (documented here and in docs/ERROR_LOG.md):
  On successful daily_run completion (exit 0, including empty-day skip),
  update only the latest (topmost) entry whose Pipeline is `daily_run`
  and Status is `open stub`. Other pipelines are not auto-recovered.
"""

from __future__ import annotations

import os
import re
import traceback
from datetime import datetime
from pathlib import Path

from token_usage import ist_now

ROOT = Path(__file__).resolve().parent
DEFAULT_RUNTIME_LOG = ROOT / "logs" / "errors.log"
DEFAULT_JOURNAL = ROOT / "docs" / "ERROR_LOG.md"
ENTRIES_MARKER = "<!-- entries -->"

SECRET_ENV_NAMES = (
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TWITTERAPI_IO_KEY",
    "BLUETICKS_API_KEY",
    "BLUETICKS_TO",
    "BLUETICKS_TO_OVERRIDE",
    "BLUETICKS_TO_OVERRIDE_DATE",
    "WHATSAPP_TOKEN",
    "WHATSAPP_TO",
    "WHATSAPP_PHONE_NUMBER_ID",
)

_JOURNAL_HEADER = """# Error journal

Human-readable debug/fix record for CR_workflow. **Newest entries first.**

**Who writes what**
- Scripts auto-append **open stubs** on job-level failures, and append the same events (plus LLM hard failures and failed Telegram/WhatsApp sends of the analyst brief) to `logs/errors.log`. API keys, bot tokens, and chat ids are redacted.
- If a later **`daily_run` succeeds** (exit 0) while the latest `daily_run` stub is still **open stub**, scripts mark that stub **recovered**. That means the job ran to completion, not that the root cause is proven.
- Full RCA (symptom / impact / root cause / fix) is written when we debug in chat. Past issues from this project are backfilled below as **fixed**.

**Status values:** `open stub` · `recovered` · `fixed`

**Recovery rule:** on successful `daily_run`, update only the **latest** (topmost) entry whose **Pipeline** is `daily_run` and **Status** is `open stub`. Pipelines `yt_summarize` and `analyst_brief` are not auto-recovered.

**Entry template:** Date, Symptom, Impact, Root cause, Fix, Files touched, Status.

"""

_BOT_TOKEN = re.compile(r"\b\d{8,}:[A-Za-z0-9_-]{20,}\b")
_SK_KEY = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
_BT_LIVE = re.compile(r"bt_live_[A-Za-z0-9_-]+")
_BEARER = re.compile(r"Bearer\s+\S+", re.I)
_KEY_ASSIGN = re.compile(
    r"(api[_-]?key|bot[_-]?token|token|password|authorization)\s*[:=]\s*\S+",
    re.I,
)
_CHAT_ID_LABEL = re.compile(
    r"(chat_id|TELEGRAM_CHAT_ID|chat['\"]?\s*:\s*\{\s*['\"]id['\"]\s*:)\s*[\"']?-?\d+",
    re.I,
)
_BOT_URL = re.compile(r"(https://api\.telegram\.org/bot)[^/\s]+", re.I)
_FENCE = "```"


def redact(text: str) -> str:
    """Strip API keys, bot tokens, and chat ids. Never log secrets."""
    s = text if isinstance(text, str) else str(text or "")
    secrets = []
    for name in SECRET_ENV_NAMES:
        val = (os.getenv(name) or "").strip()
        if val:
            secrets.append(val)
    secrets.sort(key=len, reverse=True)
    for val in secrets:
        if val:
            s = s.replace(val, "[redacted]")
    s = _BOT_URL.sub(r"\1[redacted]", s)
    s = _BOT_TOKEN.sub("[redacted]", s)
    s = _SK_KEY.sub("[redacted]", s)
    s = _BT_LIVE.sub("[redacted]", s)
    s = _BEARER.sub("Bearer [redacted]", s)
    s = _KEY_ASSIGN.sub(r"\1=[redacted]", s)
    s = _CHAT_ID_LABEL.sub(r"\1 [redacted]", s)
    return s


def _stamp(when: datetime | None = None) -> str:
    return ist_now(when).strftime("%Y-%m-%d %H:%M:%S %Z")


def _ensure_journal_header(text: str) -> str:
    if ENTRIES_MARKER in text:
        return text
    body = text.strip()
    if not body:
        return _JOURNAL_HEADER + ENTRIES_MARKER + "\n"
    return body + "\n\n" + ENTRIES_MARKER + "\n"


def format_stub(
    *,
    pipeline: str,
    symptom: str,
    traceback_summary: str = "",
    when: datetime | None = None,
) -> str:
    stamp = _stamp(when)
    clean_symptom = redact(symptom).replace("\n", " ").strip()[:400]
    tb = redact(traceback_summary or "").replace(_FENCE, "'''").strip()
    if len(tb) > 2500:
        tb = tb[:2500] + "\n..."
    return (
        f"## {stamp} — {pipeline} exception (open stub)\n"
        f"\n"
        f"- **Date:** {stamp}\n"
        f"- **Pipeline:** {pipeline}\n"
        f"- **Symptom:** {clean_symptom or 'uncaught exception'}\n"
        f"- **Impact:** job exited non-zero\n"
        f"- **Root cause:** *(stub — not yet diagnosed)*\n"
        f"- **Fix:** *(pending)*\n"
        f"- **Files touched:** —\n"
        f"- **Status:** open stub\n"
        f"- **Traceback summary:**\n"
        f"{_FENCE}\n"
        f"{tb or '(none)'}\n"
        f"{_FENCE}\n"
    )


def append_runtime_error(
    pipeline: str,
    detail: str,
    traceback_text: str | None = None,
    *,
    path: Path | None = None,
    when: datetime | None = None,
) -> None:
    """Append one block to logs/errors.log. Never raises to the caller."""
    dest = path or DEFAULT_RUNTIME_LOG
    stamp = _stamp(when)
    lines = [f"{stamp} | {pipeline} | {redact(detail).replace(chr(10), ' ').strip()}"]
    tb = redact((traceback_text or "").strip())
    if tb:
        for row in tb.splitlines()[:40]:
            lines.append(f"  {row}")
    block = "\n".join(lines) + "\n"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("a", encoding="utf-8", errors="replace") as f:
            f.write(block)
    except OSError:
        pass


def prepend_journal_entry(entry: str, *, path: Path | None = None) -> None:
    dest = path or DEFAULT_JOURNAL
    try:
        existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
        text = _ensure_journal_header(existing)
        pre, post = text.split(ENTRIES_MARKER, 1)
        post = post.lstrip("\n")
        parts = [pre.rstrip(), "", ENTRIES_MARKER, "", entry.strip(), ""]
        if post:
            parts.append(post if post.endswith("\n") else post + "\n")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(parts), encoding="utf-8")
    except OSError:
        pass


def record_job_failure(
    pipeline: str,
    detail: str,
    *,
    traceback_text: str | None = None,
    runtime_log: Path | None = None,
    journal: Path | None = None,
    when: datetime | None = None,
) -> None:
    """Job-level failure: errors.log + ERROR_LOG.md open stub."""
    tb = traceback_text
    if tb is None:
        tb = traceback.format_exc()
        if tb and tb.strip() == "NoneType: None":
            tb = ""
    append_runtime_error(
        pipeline, detail, tb, path=runtime_log, when=when
    )
    prepend_journal_entry(
        format_stub(
            pipeline=pipeline,
            symptom=detail,
            traceback_summary=tb or "",
            when=when,
        ),
        path=journal,
    )


def _is_open_stub(entry: str, pipeline: str) -> bool:
    if not re.search(
        rf"^\s*- \*\*Pipeline:\*\*\s*{re.escape(pipeline)}\s*$",
        entry,
        re.M,
    ):
        return False
    return bool(re.search(r"^\s*- \*\*Status:\*\*\s*open stub\s*$", entry, re.M))


def _apply_recovered(entry: str, pipeline: str, when: datetime | None) -> str:
    stamp = _stamp(when)
    note = (
        f"- **Recovery:** {stamp} `{pipeline}` completed successfully. "
        "This marks recovery of the job, not a proven root-cause writeup.\n"
    )
    out = re.sub(r"\(open stub\)", "(recovered)", entry, count=1)
    out = re.sub(
        r"^(\s*- \*\*Status:\*\*)\s*open stub\s*$",
        r"\1 recovered",
        out,
        count=1,
        flags=re.M,
    )
    out = re.sub(
        r"(^\s*- \*\*Status:\*\*\s*recovered\s*\n)",
        r"\1" + note,
        out,
        count=1,
        flags=re.M,
    )
    return out


def mark_recovered(
    pipeline: str = "daily_run",
    *,
    journal: Path | None = None,
    when: datetime | None = None,
) -> bool:
    """Mark the latest open stub for `pipeline` as recovered. Returns True if updated."""
    dest = journal or DEFAULT_JOURNAL
    try:
        if not dest.is_file():
            return False
        text = dest.read_text(encoding="utf-8")
        if ENTRIES_MARKER not in text:
            return False
        pre, post = text.split(ENTRIES_MARKER, 1)
        parts = re.split(r"(?=^## )", post, flags=re.M)
        found = False
        out: list[str] = []
        for part in parts:
            if (
                not found
                and part.lstrip().startswith("## ")
                and _is_open_stub(part, pipeline)
            ):
                out.append(_apply_recovered(part, pipeline, when))
                found = True
            else:
                out.append(part)
        if not found:
            return False
        dest.write_text(pre + ENTRIES_MARKER + "".join(out), encoding="utf-8")
        return True
    except OSError:
        return False
