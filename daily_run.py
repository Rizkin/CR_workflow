#!/usr/bin/env python3
"""Daily 7:00 a.m. IST orchestrator: summarize → digest → analyst brief → Telegram/WhatsApp → token CSV.

Scheduled Task: "CR_workflow Daily Brief". Run now without touching the schedule:

    .\\.venv\\Scripts\\python.exe daily_run.py --once
    .\\.venv\\Scripts\\python.exe daily_run.py --dry-run
    .\\.venv\\Scripts\\python.exe daily_run.py --date 2026-08-25
    .\\.venv\\Scripts\\python.exe daily_run.py --register-task
"""

from __future__ import annotations

import argparse
import html
import os
import re
import socket
import subprocess
import sys
import time
import traceback
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
load_dotenv(ROOT / ".env")

from token_usage import (  # noqa: E402
    DEFAULT_CSV_PATH,
    DEFAULT_LOOKBACK_DAYS,
    flush_usage_to_csv,
    ist_content_window,
    ist_morning_log_stamp,
    ist_now,
    ist_yesterday_window,
    parse_iso_date,
    reset_usage,
)
import yt_summarize as yts  # noqa: E402
import tweet_pull  # noqa: E402
from brief_core import BriefError, default_output_path, run_pipeline, write_brief_artifacts  # noqa: E402
from llm_client import LlmError, default_model, preflight_llm, reset_backend  # noqa: E402
import whisper_local  # noqa: E402
from error_log import mark_recovered, record_job_failure, redact  # noqa: E402
import whatsapp_send  # noqa: E402

TASK_NAME = "CR_workflow Daily Brief"
CHANNELS_FILE = ROOT / "channels.txt"
SAVE_DIR = ROOT / "summaries"
LOG_DIR = ROOT / "logs"
PYTHON_EXE = ROOT / ".venv" / "Scripts" / "python.exe"

_LOG_FP = None


class _Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for stream in self.streams:
            try:
                stream.write(data)
                stream.flush()
            except OSError:
                pass
        return len(data) if isinstance(data, str) else 0

    def flush(self):
        for stream in self.streams:
            try:
                stream.flush()
            except OSError:
                pass

    def reconfigure(self, **kwargs):
        for stream in self.streams:
            rec = getattr(stream, "reconfigure", None)
            if rec is None:
                continue
            try:
                rec(**kwargs)
            except (AttributeError, OSError, ValueError, TypeError):
                pass


def log(msg: str) -> None:
    yts.safe_print(f"[daily-run] {msg}")


def format_failure_ping(*, content_day: date, log_name: str, detail: str = "") -> str:
    """Short Telegram text. Never includes API keys or .env values."""
    parts = [f"CR_workflow daily brief failed for {content_day.isoformat()}."]
    cleaned = _redact(detail)
    if cleaned:
        parts.append(cleaned[:180])
    parts.append(f"See logs/{log_name}.")
    return " ".join(parts)


def _redact(text: str) -> str:
    return redact(text).replace("\n", " ").strip()


def setup_run_log(morning_ymd: str) -> Path:
    global _LOG_FP
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"daily_{morning_ymd}.log"
    _LOG_FP = path.open("a", encoding="utf-8", errors="replace")
    stamp = ist_now().strftime("%Y-%m-%d %H:%M:%S %Z")
    _LOG_FP.write(f"\n===== daily_run {stamp} =====\n")
    _LOG_FP.flush()
    sys.stdout = _Tee(sys.stdout, _LOG_FP)
    sys.stderr = _Tee(sys.stderr, _LOG_FP)
    yts._configure_stdio()
    return path


def wait_for_network(seconds: int = 90) -> bool:
    deadline = time.time() + max(0, seconds)
    while True:
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=3).close()
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(3)


def _summarizer_args(content_day: date, *, no_telegram: bool) -> argparse.Namespace:
    start, end = ist_content_window(content_day, DEFAULT_LOOKBACK_DAYS)
    return argparse.Namespace(
        url=None,
        channels=str(CHANNELS_FILE),
        days=DEFAULT_LOOKBACK_DAYS,
        ist_yesterday=False,
        date=content_day.isoformat(),
        content_window=(start, end),
        max_minutes=yts.MAX_VIDEO_MINUTES,
        model=yts.DEFAULT_MODEL,
        lang="en",
        no_telegram=no_telegram,
        save_dir=str(SAVE_DIR),
        whisper_model=None,
        keep_audio=False,
        request_delay=yts.REQUEST_DELAY_SECONDS,
        caption_delay=yts.CAPTION_DELAY_SECONDS,
        channel_delay=yts.CHANNEL_DELAY_SECONDS,
        max_retries=yts.MAX_RETRIES,
        digest=False,
        digest_docx=None,
        no_auto_digest=True,
    )


def send_or_fail(path: Path, caption: str) -> None:
    if yts.send_telegram_document(path, caption):
        log(f"Sent Telegram document: {path.name}")
        return
    if not (yts.TELEGRAM_BOT_TOKEN and yts.TELEGRAM_CHAT_ID):
        raise yts.SummarizerError(
            "Telegram is not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID); "
            "analyst-brief file send skipped"
        )
    raise yts.SummarizerError(f"Telegram sendDocument failed for {path.name}")


def send_whatsapp_or_skip(path: Path, caption: str) -> None:
    """Best-effort Blueticks send. Missing keys or API errors do not fail the job."""
    whatsapp_send.apply_dotenv_recipient_vars(ROOT / ".env")
    dest = whatsapp_send.masked_to()
    try:
        status = whatsapp_send.send_brief_document(path, caption)
    except Exception as e:
        log(f"WhatsApp send failed: {type(e).__name__} to={dest}")
        return
    if status == whatsapp_send.SENT:
        log(f"Sent WhatsApp document: {path.name} to={dest}")
    elif status == whatsapp_send.SENT_TEXT:
        log(f"Sent WhatsApp text fallback for {path.name} to={dest}")
    elif status == whatsapp_send.SKIPPED:
        if whatsapp_send.missing_recipient():
            log(
                "WhatsApp skipped; BLUETICKS_TO is missing "
                "(set E.164 like +6145xxxxxxxx); analyst-brief file send skipped"
            )
        else:
            log(
                "WhatsApp is not configured (set BLUETICKS_API_KEY and BLUETICKS_TO); "
                "analyst-brief file send skipped"
            )
    else:
        log(
            f"WhatsApp send failed for {path.name} to={dest}; "
            "brief remains on disk; job continues"
        )


def run_job(content_day: date, *, no_telegram: bool) -> int:
    """Full stack for one IST content day. Returns process exit code.

    GPU phases (never overlap Whisper and Ollama):
      0 preflight (CPU)
      1 captions for all videos (no GPU)
      2 queued Whisper, then unload Whisper
      3 summarize (Ollama)
      3b X desk tweets (twitterapi.io + Ollama)
      3c digest (Ollama; skipped when newly_summarized < 1)
      4 analyst brief (Ollama)
      5 Telegram + Blueticks WhatsApp + token CSV (CPU; CSV flushed in main)
    """
    reset_usage()
    reset_backend()
    job_t0 = time.perf_counter()
    # preflight_llm → ensure_ollama_running: start the desktop app if /api/tags is down.
    status = preflight_llm()
    log(f"Phase 0 preflight: {status} ({time.perf_counter() - job_t0:.1f}s)")
    log(f"Whisper: {whisper_local.preflight_whisper(required=False)}")
    ns = _summarizer_args(content_day, no_telegram=True)
    ns.model = default_model()
    yts.MAX_RETRIES = max(0, int(ns.max_retries))
    win_start, win_end = ns.content_window
    log(
        f"Content day {content_day.isoformat()} IST | "
        f"listing window {win_start.strftime('%Y-%m-%d %H:%M')} <= t < "
        f"{win_end.strftime('%Y-%m-%d %H:%M')} IST ({DEFAULT_LOOKBACK_DAYS} day(s)) | "
        f"outputs digest_{content_day.strftime('%Y%m%d')}.md/.docx, "
        f"analyst-brief-{content_day.isoformat()}.docx | model={ns.model}"
    )
    log("Phase 1–3: captions (no GPU) → Whisper → unload → Ollama summarize")
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
    log(f"Channel pass: newly_summarized={newly} exit={rc}")

    log("Phase 3b: X desk tweets (after YouTube, before digest)")
    t_tweets = time.perf_counter()
    tweet_path = tweet_pull.run_for_content_day(
        content_day,
        save_dir=SAVE_DIR,
        model=ns.model,
        lookback_days=DEFAULT_LOOKBACK_DAYS,
    )
    log(f"X desk wall {time.perf_counter() - t_tweets:.1f}s path={tweet_path or 'skipped'}")

    if newly < 1:
        log(
            f"No new videos; skipping digest, analyst brief, and the analyst-brief Telegram/WhatsApp send "
            f"(X desk file is still written when tweets exist). "
            f"Job wall {time.perf_counter() - job_t0:.1f}s"
        )
        return rc

    channels = yts.parse_channels_file(Path(ns.channels))
    t_digest = time.perf_counter()
    result = yts.build_and_deliver_digest(ns, channel_urls=channels)
    log(f"Digest wall {time.perf_counter() - t_digest:.1f}s")
    if result is None:
        log("ERROR: at least one new video but digest was not built")
        return 1
    _md_path, docx_path = result
    log(
        f"Digest kept local (not sent to Telegram): {_md_path.name} + {docx_path.name}"
    )

    log(f"Phase 4: analyst brief from {docx_path.name} (Ollama / LLM) ...")
    t_brief = time.perf_counter()
    markdown, meta = run_pipeline(
        docx_path, model=ns.model, date_override=content_day.isoformat()
    )
    log(f"Phase 4 brief wall {time.perf_counter() - t_brief:.1f}s")
    out = write_brief_artifacts(
        markdown, default_output_path(docx_path, content_day.isoformat())
    )
    log(f"Wrote {out}")
    counts = meta.get("desk_counts") or {}
    desk_bits = ", ".join(f"{k}={v}" for k, v in counts.items() if v)
    log(f"Items: {meta.get('item_count')} | desks: {desk_bits or 'none'}")
    if not no_telegram:
        caption = f"Analyst brief {content_day.isoformat()}"
        try:
            send_or_fail(out, caption)
        finally:
            send_whatsapp_or_skip(out, caption)
    log(f"Job wall {time.perf_counter() - job_t0:.1f}s")
    return rc


def send_failure_ping(content_day: date, log_name: str, detail: str, *, enabled: bool) -> None:
    if not enabled:
        log("Failure ping skipped (--no-telegram).")
        return
    text = format_failure_ping(content_day=content_day, log_name=log_name, detail=detail)
    try:
        if yts.send_telegram(text):
            log("Sent failure Telegram ping.")
        else:
            log("Failure ping not sent (Telegram not configured).")
    except Exception as e:
        log(f"Failure ping itself failed: {type(e).__name__}")
    try:
        whatsapp_send.apply_dotenv_recipient_vars(ROOT / ".env")
        dest = whatsapp_send.masked_to()
        status = whatsapp_send.send_text(text)
        if status == whatsapp_send.SENT:
            log(f"Sent failure WhatsApp ping to={dest}.")
        elif status == whatsapp_send.SKIPPED:
            if whatsapp_send.missing_recipient():
                log("Failure WhatsApp ping skipped; BLUETICKS_TO is missing.")
            else:
                log("Failure WhatsApp ping skipped (not configured).")
        else:
            log(f"Failure WhatsApp ping not sent to={dest}.")
    except Exception as e:
        log(f"Failure WhatsApp ping itself failed: {type(e).__name__}")


def os_timezone_name() -> str:
    try:
        proc = subprocess.run(
            ["tzutil", "/g"], capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except OSError:
        pass
    return ""


def _task_xml(start_boundary: str, python_exe: Path, workdir: Path) -> str:
    cmd = html.escape(str(python_exe))
    cwd = html.escape(str(workdir))
    user = html.escape(os.environ.get("USERNAME", ""))
    domain = html.escape(os.environ.get("USERDOMAIN", ""))
    user_id = f"{domain}\\{user}" if domain and user else user
    user_el = f"<UserId>{user_id}</UserId>" if user_id else ""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>CR_workflow daily YouTube digest + analyst brief at 07:00 India Standard Time. Laptop should stay plugged in and logged on (screen lock OK); do not shut down or log out.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{html.escape(start_boundary)}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      {user_el}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>true</WakeToRun>
    <ExecutionTimeLimit>PT6H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{cmd}</Command>
      <Arguments>daily_run.py</Arguments>
      <WorkingDirectory>{cwd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def enable_ac_wake_timers() -> str:
    """Allow AC wake timers on the current power scheme. Returns a short status string."""
    try:
        set_idx = subprocess.run(
            ["powercfg", "/SETACVALUEINDEX", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        activate = subprocess.run(
            ["powercfg", "/SETACTIVE", "SCHEME_CURRENT"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if set_idx.returncode == 0 and activate.returncode == 0:
            return "AC wake timers enabled on SCHEME_CURRENT (RTCWAKE=1)."
        err = (set_idx.stderr or set_idx.stdout or activate.stderr or "").strip()[:300]
        return f"Could not set AC wake timers (may need admin): {err or 'powercfg failed'}"
    except OSError as e:
        return f"Could not run powercfg: {e}"


def register_scheduled_task() -> int:
    tz_name = os_timezone_name()
    python_exe = PYTHON_EXE if PYTHON_EXE.is_file() else Path(sys.executable)
    today_ist = ist_now().date()
    if tz_name == "India Standard Time":
        start_boundary = f"{today_ist.isoformat()}T07:00:00"
        log(f"OS timezone is {tz_name}; task StartBoundary local 07:00 ({start_boundary}).")
    else:
        start_boundary = f"{today_ist.isoformat()}T01:30:00Z"
        log(
            f"OS timezone is {tz_name or 'unknown'} (not India Standard Time); "
            f"task StartBoundary 01:30 UTC = 07:00 IST ({start_boundary})."
        )
    xml = _task_xml(start_boundary, python_exe, ROOT)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    xml_path = LOG_DIR / "CR_workflow_Daily_Brief.xml"
    xml_path.write_text(xml, encoding="utf-16")
    create = subprocess.run(
        ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if create.returncode != 0:
        log("schtasks create with UserId failed; retrying without UserId ...")
        xml_no_user = re.sub(r"\s*<UserId>.*?</UserId>", "", xml, count=1, flags=re.S)
        xml_path.write_text(xml_no_user, encoding="utf-16")
        create = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    if create.returncode != 0:
        log(f"schtasks create failed: {(create.stderr or create.stdout or '').strip()[:500]}")
        return create.returncode or 1
    log((create.stdout or "").strip() or f"Created task {TASK_NAME!r}")
    log(enable_ac_wake_timers())
    log(
        "Task logon: Run only when user is logged on (no password stored). "
        "Overnight: leave the session logged on (lock OK), plugged into AC, do not shut down."
    )
    return 0


def query_scheduled_task() -> str:
    proc = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return out


def print_dry_run(content_day: date, morning_ymd: str) -> None:
    start, end = ist_content_window(content_day, DEFAULT_LOOKBACK_DAYS)
    ymd = content_day.strftime("%Y%m%d")
    log(f"Now IST: {ist_now().strftime('%Y-%m-%d %H:%M:%S %Z')}")
    log(f"Content day (IST yesterday unless --date): {content_day.isoformat()}")
    log(
        f"Listing window ({DEFAULT_LOOKBACK_DAYS} IST day(s)): "
        f"{start.strftime('%Y-%m-%d %H:%M')} <= t < "
        f"{end.strftime('%Y-%m-%d %H:%M')} Asia/Kolkata"
    )
    log(f"X desk: {SAVE_DIR / tweet_pull.X_DESK_NAME / f'{ymd}_tweets.md'}")
    log(f"X desk brief: {SAVE_DIR / tweet_pull.X_DESK_NAME / f'{ymd}_brief.md'}")
    log(f"X desk review: {SAVE_DIR / tweet_pull.X_DESK_NAME / f'{ymd}_review.md'}")
    log(f"Digest: {SAVE_DIR / f'digest_{ymd}.md'} + .docx")
    log(f"Analyst brief: {SAVE_DIR / f'analyst-brief-{content_day.isoformat()}.docx'}")
    log(f"Token CSV: {DEFAULT_CSV_PATH} row date={content_day.isoformat()}")
    log(f"Log file: {LOG_DIR / f'daily_{morning_ymd}.log'}")
    log(f"Task name: {TASK_NAME}")
    log("Dry-run: no YouTube, twitterapi.io, Ollama, OpenRouter, Telegram, WhatsApp, or CSV write.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Daily IST orchestrator for CR_workflow (summaries + digest + analyst brief)."
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Run the job now (does not change the Scheduled Task time). Default action is also a run.",
    )
    p.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        default=None,
        help="IST content day to cover (default: previous IST calendar day).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the IST window and output paths; no APIs, no Telegram/WhatsApp, no CSV write.",
    )
    p.add_argument(
        "--register-task",
        action="store_true",
        help=f"Create/overwrite Windows Task Scheduler job {TASK_NAME!r} at 07:00 IST.",
    )
    p.add_argument(
        "--query-task",
        action="store_true",
        help="Print schtasks /Query for the daily task and exit.",
    )
    p.add_argument(
        "--no-telegram",
        action="store_true",
        help="Write digest/brief files but do not send Telegram or WhatsApp (including failure pings).",
    )
    p.add_argument(
        "--skip-network-wait",
        action="store_true",
        help="Do not wait for network after wake (tests / already-online sessions).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.date:
        try:
            content_day = parse_iso_date(args.date)
        except ValueError:
            yts.safe_print("ERROR: --date must be YYYY-MM-DD", file=sys.stderr)
            return 2
    else:
        content_day = ist_yesterday_window()[2]
    morning_ymd = ist_morning_log_stamp()

    if args.register_task:
        rc = register_scheduled_task()
        log(query_scheduled_task())
        return rc
    if args.query_task:
        yts.safe_print(query_scheduled_task())
        return 0

    log_path = setup_run_log(morning_ymd)
    log(f"Log: {log_path}")
    if args.dry_run:
        print_dry_run(content_day, morning_ymd)
        return 0

    if not args.skip_network_wait:
        log("Waiting for network (wake-from-sleep) ...")
        if not wait_for_network(90):
            log("WARNING: network not reachable after wait; continuing anyway")

    rc = 0
    detail = ""
    tb = ""
    try:
        rc = run_job(content_day, no_telegram=args.no_telegram)
    except (yts.SummarizerError, BriefError, LlmError, tweet_pull.TweetPullError) as e:
        rc = 1
        detail = str(e)
        tb = traceback.format_exc()
        log(f"ERROR: {_redact(detail)}")
    except Exception as e:
        rc = 1
        detail = f"{type(e).__name__}: {e}"
        tb = traceback.format_exc()
        log(f"ERROR: {_redact(detail)}")
    finally:
        try:
            row = flush_usage_to_csv(content_day)
            log(
                f"Token CSV upsert {row.get('date')}: "
                f"prompt={row.get('prompt_tokens')} completion={row.get('completion_tokens')} "
                f"total={row.get('total_tokens')} usd_est={row.get('usd_est')} "
                f"model={row.get('model') or '-'}"
            )
        except Exception as e:
            log(f"WARNING: token CSV upsert failed: {type(e).__name__}")
            if rc == 0:
                rc = 1
                detail = detail or f"token CSV upsert failed: {type(e).__name__}"
                tb = tb or traceback.format_exc()

    if rc != 0:
        record_job_failure("daily_run", detail or "daily_run failed", traceback_text=tb)
        send_failure_ping(
            content_day,
            log_path.name,
            detail,
            enabled=not args.no_telegram,
        )
    else:
        # Latest open stub for daily_run only (same IST day is not required).
        mark_recovered("daily_run")
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        yts.safe_print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
