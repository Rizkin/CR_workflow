#!/usr/bin/env python3
"""
analyst_brief.py — Daily Digest → Analyst Brief.

Reads a digest_YYYYMMDD.docx (H2 source sections + TL;DR), segments and
enriches items via Ollama (OpenRouter optional fallback), then renders
deterministic Obsidian markdown.

Usage:
    python analyst_brief.py summaries/digest_20260825.docx
    python analyst_brief.py summaries/digest_20260825.docx -o summaries/analyst-brief-2026-08-25.md
    python analyst_brief.py summaries/digest_20260825.docx --model google/gemini-2.5-flash

Output (default): summaries/analyst-brief-YYYY-MM-DD.md next to the digest.
Re-running the same input writes the same path (content may vary slightly).

Does not fetch YouTube, does not invent market levels.
Uses Ollama qwen3.5:2b by default (LLM_BACKEND=ollama). OpenRouter is optional
fallback if Ollama is down or LLM_BACKEND=openrouter.
Pass --telegram to sendDocument the brief only (never the digest).
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from brief_core import (  # noqa: E402
    DEFAULT_MODEL,
    BriefError,
    _configure_stdio,
    default_output_path,
    log,
    run_pipeline,
)
from error_log import record_job_failure  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Turn a Daily Digest .docx into an Obsidian analyst brief.",
    )
    p.add_argument(
        "docx",
        type=Path,
        help="Path to digest_YYYYMMDD.docx",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .md path (default: <digest-dir>/analyst-brief-YYYY-MM-DD.md)",
    )
    p.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help="LLM model id (default: OLLAMA_MODEL / OPENROUTER_MODEL from .env)",
    )
    p.add_argument(
        "--date",
        default=None,
        metavar="YYYY-MM-DD",
        help="Override brief date (default: heading, else digest_YYYYMMDD.docx)",
    )
    p.add_argument(
        "--telegram",
        action="store_true",
        help="Send this brief .md via Telegram sendDocument (does not send the digest).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    docx = args.docx.expanduser()
    if not docx.is_file():
        log(f"File not found: {docx}")
        return 1
    if docx.suffix.lower() != ".docx":
        log("Input must be a .docx Daily Digest")
        return 1
    try:
        markdown, meta = run_pipeline(docx, model=args.model, date_override=args.date)
    except BriefError as e:
        log(str(e))
        record_job_failure("analyst_brief", str(e), traceback_text=traceback.format_exc())
        return 1
    except Exception as e:
        log(f"{type(e).__name__}: {e}")
        record_job_failure(
            "analyst_brief",
            f"{type(e).__name__}: {e}",
            traceback_text=traceback.format_exc(),
        )
        return 1
    out = args.output or default_output_path(docx, meta["date_iso"])
    out = out.expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(markdown, encoding="utf-8")
    log(f"Wrote {out}")
    counts = meta["desk_counts"]
    desk_bits = ", ".join(f"{k}={v}" for k, v in counts.items() if v)
    log(f"Items: {meta['item_count']} | desks: {desk_bits or 'none'}")
    log(f"Sources: {', '.join(meta['sources'])}")
    if args.telegram:
        from yt_summarize import SummarizerError as TelegramError
        from yt_summarize import send_telegram_document

        caption = f"Analyst brief {meta['date_iso']}"
        try:
            if send_telegram_document(out, caption):
                log(f"Sent Telegram document: {out.name}")
            else:
                log(
                    "Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID); "
                    "brief written, send skipped."
                )
        except TelegramError as e:
            log(str(e))
            record_job_failure(
                "analyst_brief",
                f"Telegram sendDocument failed: {e}",
                traceback_text=traceback.format_exc(),
            )
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Interrupted.")
        sys.exit(130)
    except Exception as e:
        log(f"{type(e).__name__}: {e}")
        record_job_failure(
            "analyst_brief",
            f"{type(e).__name__}: {e}",
            traceback_text=traceback.format_exc(),
        )
        sys.exit(1)
