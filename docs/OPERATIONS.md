# Operations

How to run CR_workflow locally and how the 7:00 a.m. IST job is supposed to behave. Architecture and module roles: [ARCHITECTURE.md](ARCHITECTURE.md). Debug journal: [ERROR_LOG.md](ERROR_LOG.md).

## Run locally

From `d:\CR_workflow` (venv interpreter):

```powershell
cd d:\CR_workflow
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy env.example .env   # once; then fill key values in .env (never commit it)
```

| Command | What it does |
| --- | --- |
| `.\.venv\Scripts\python.exe daily_run.py --dry-run` | Print IST window and output paths; no YouTube, OpenRouter, Telegram, or CSV write |
| `.\.venv\Scripts\python.exe daily_run.py --once` | Full job now (does not change the Scheduled Task time) |
| `.\.venv\Scripts\python.exe daily_run.py --date 2026-08-25` | Same stack for a specific IST content day |
| `.\.venv\Scripts\python.exe daily_run.py --once --no-telegram` | Write files; skip brief send and failure pings |
| `.\.venv\Scripts\python.exe yt_summarize.py VIDEO_ID --no-telegram` | One video, print locally |
| `.\.venv\Scripts\python.exe yt_summarize.py --channels channels.txt --no-telegram` | Channel pass; digest local if anything new |
| `.\.venv\Scripts\python.exe yt_summarize.py --digest --date 2026-08-25` | Rebuild digest from on-disk summaries |
| `.\.venv\Scripts\python.exe analyst_brief.py summaries\digest_20260825.docx` | Brief only (no YouTube) |
| `.\.venv\Scripts\python.exe test_token_usage.py` | IST window + CSV unit tests |
| `.\.venv\Scripts\python.exe test_captions.py` | Caption 429 vs missing-track classification |
| `.\.venv\Scripts\python.exe test_error_log.py` | Redaction + stub/recovered unit tests |

Already-saved per-video `.md` files are skipped (no re-summarize). Do not re-run a full channel scrape or OpenRouter digest/brief just to inspect docs. After a YouTube **429 / IpBlocked** on captions, **wait** (tens of minutes to hours) before rerunning the 14-video job — a tight rerun makes the block worse.

## Task Scheduler

- **Name:** `CR_workflow Daily Brief`
- **Time:** **07:00 India Standard Time** every day
- **Entry:** `.venv\Scripts\python.exe daily_run.py` with working directory `d:\CR_workflow`
- `--register-task` overwrites that same name. If the OS timezone is already `India Standard Time`, the trigger is local 07:00; otherwise 01:30 UTC (07:00 IST).

```powershell
cd d:\CR_workflow
.\.venv\Scripts\python.exe daily_run.py --register-task
schtasks /Query /TN "CR_workflow Daily Brief" /V /FO LIST
```

`--register-task` also tries to enable AC wake timers on `SCHEME_CURRENT` (`RTCWAKE=1`).

## Power / sleep

The task is **Run only when user is logged on** (no Windows password stored in git or scripts) plus **WakeToRun**.

Overnight:

- Leave the laptop **plugged into AC / charger**
- **Sleep is OK**; do not shut down
- **Do not log out** (screen lock is fine)

`daily_run.py` waits up to ~90 seconds for the network after wake (`--skip-network-wait` for tests).

## Empty-day skip

If **zero** videos are newly summarized: skip digest, skip analyst brief, skip the brief file send. Exit **0**. Still upsert today’s `token_usage.csv` row (often 0). **No** failure Telegram ping. “No new videos” is success.

## Failure Telegram ping

If the Python job **exits non-zero** (API error, crash, Telegram `sendDocument` of the brief fails), send a **short text** ping that it failed. The ping includes the content day, a redacted detail snippet, and the `logs/daily_*.log` name. It never includes API keys, bot tokens, or chat ids.

`--no-telegram` skips both the brief file send and the failure ping.

## `token_usage.csv`

Path: `d:\CR_workflow\token_usage.csv`. One row per IST **content** day (the day the 7:00 a.m. job covers, i.e. yesterday IST). Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. A second run on the same day **adds** tokens. Counts come from OpenRouter usage; Groq is not logged.

## Logs

| File | What |
| --- | --- |
| `logs/daily_YYYYMMDD.log` | Full job stdout/stderr for that **run-morning** IST date (tee from `daily_run`) |
| `logs/errors.log` | Append-only runtime errors: uncaught exceptions, failed Telegram send of the brief, OpenRouter hard failures. Secrets redacted. |
| `docs/ERROR_LOG.md` | Human journal (newest first). Scripts add **open stubs** on job failure; successful `daily_run` marks the latest `daily_run` open stub **recovered**. Full RCA is written when debugging. |

`logs/` gitignores log contents; keep `.gitignore` itself.

## `.env` keys (names only)

Copy `env.example` to `.env`. Values never belong in logs, git, or chat.

**Required for summarization / brief**

- `OPENROUTER_API_KEY`
- `OPENROUTER_MODEL` (optional; default `anthropic/claude-haiku-4.5`)

**Telegram (delivery + failure ping)**

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

**Whisper fallback (last resort)**

- `GROQ_API_KEY` — optional. Used when captions are truly missing, or after timedtext 429 **and** yt-dlp `.vtt` still fail. If unset on a 429, that video is skipped with “YouTube rate-limited captions” (batch continues).
- `GROQ_WHISPER_MODEL`

**Optional tuning (see `env.example`)**

- `MAX_WORDS_SINGLE_PASS`, `AUDIO_SEGMENT_SECONDS`
- `REQUEST_DELAY_SECONDS` (default **15**), `CAPTION_DELAY_SECONDS` (default same; sleep **before** each caption API in a channel batch), `CHANNEL_DELAY_SECONDS` (default **15**), `MAX_RETRIES`, `CAPTION_MAX_RETRIES` (default **4** → 5 timedtext attempts), `CAPTION_BACKOFF_MIN_SECONDS` / `CAPTION_BACKOFF_MAX_SECONDS` (15s–120s), `CHANNEL_INSPECT_LIMIT`
- `MAX_VIDEO_MINUTES`
- `OPENROUTER_PRICE_IN_PER_M`, `OPENROUTER_PRICE_OUT_PER_M`
