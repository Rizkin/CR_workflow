#!/usr/bin/env python3
"""
analyst_brief.py — Daily Digest → Analyst Brief.

Reads a digest_YYYYMMDD.docx (H2 source sections + TL;DR), segments and
enriches items via Ollama (OpenRouter optional fallback), then renders
deterministic Obsidian markdown.

Usage:
    python analyst_brief.py summaries/digest_20260825.docx
    python analyst_brief.py summaries/digest_20260825.docx -o summaries/analyst-brief-2026-08-25.docx
    python analyst_brief.py summaries/digest_20260825.docx --model google/gemini-2.5-flash

Output (default): summaries/analyst-brief-YYYY-MM-DD.docx next to the digest
(debug .md is also written). Re-running the same input writes the same path
(content may vary slightly). Telegram/WhatsApp send the .docx only.

Does not fetch YouTube, does not invent market levels.
Uses Ollama qwen3.5:2b by default (LLM_BACKEND=ollama). OpenRouter is optional
fallback if Ollama is down or LLM_BACKEND=openrouter.
Pass --telegram to sendDocument the brief on Telegram (never the digest).
If Blueticks env is set, the same file is also sent on WhatsApp.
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
    write_brief_artifacts,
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
        help="Output .docx path (default: <digest-dir>/analyst-brief-YYYY-MM-DD.docx)",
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
        help="Send this brief .docx via Telegram sendDocument (and WhatsApp/Blueticks if configured).",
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
    out = write_brief_artifacts(markdown, out.expanduser())
    log(f"Wrote {out}")
    counts = meta["desk_counts"]
    desk_bits = ", ".join(f"{k}={v}" for k, v in counts.items() if v)
    log(f"Items: {meta['item_count']} | desks: {desk_bits or 'none'}")
    log(f"Sources: {', '.join(meta['sources'])}")
    if args.telegram:
        from yt_summarize import SummarizerError as TelegramError
        from yt_summarize import send_telegram_document

        caption = f"Analyst brief {meta['date_iso']}"
        tg_failed = False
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
            tg_failed = True
        try:
            import whatsapp_send as wa

            wa.apply_dotenv_recipient_vars()
            dest = wa.masked_to()
            status = wa.send_brief_document(out, caption)
            if status == wa.SENT:
                log(f"Sent WhatsApp document: {out.name} to={dest}")
            elif status == wa.SENT_TEXT:
                log(f"Sent WhatsApp text fallback for {out.name} to={dest}")
            elif status == wa.SKIPPED:
                if wa.missing_recipient():
                    log(
                        "WhatsApp skipped; BLUETICKS_TO is missing "
                        "(set E.164 like +6145xxxxxxxx); brief written, send skipped."
                    )
                else:
                    log(
                        "WhatsApp is not configured (set BLUETICKS_API_KEY and "
                        "BLUETICKS_TO); brief written, send skipped."
                    )
            else:
                log(
                    f"WhatsApp send failed for {out.name} to={dest}; "
                    "brief remains on disk."
                )
        except Exception as e:
            log(f"WhatsApp send failed: {type(e).__name__}")
        if tg_failed:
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
