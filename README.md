# YouTube Summarizer

Terminal command that summarizes a YouTube video (concise TL;DR + key points) and posts it to Telegram.

**Pipeline:** captions (`youtube-transcript-api`, retry 429s) → yt-dlp `.vtt` subs → Groq Whisper (last resort, optional) → OpenRouter summary → local `.md` (and Telegram for a single video). A `--channels` run that newly summarizes at least one video also builds a **daily digest** (markdown + Word). The scheduled job sends **only the analyst brief** to Telegram, not the digest.

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for the 7:00 a.m. IST flow and modules, **[docs/OPERATIONS.md](docs/OPERATIONS.md)** for how to run and schedule the job, and **[docs/ERROR_LOG.md](docs/ERROR_LOG.md)** for the debug journal. Runtime failures also append to `logs/errors.log` (tokens redacted); full job stdout stays in `logs/daily_YYYYMMDD.log`.

## Setup (Windows)

```powershell
# 1. Install Python deps
pip install -r requirements.txt

# 2. Create your config
copy env.example .env
notepad .env        # fill in the keys (see below)
```

**Keys you need:**
- `OPENROUTER_API_KEY` — required. https://openrouter.ai/keys
- `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` — for delivery (see **Telegram setup** below). Leave them blank to print summaries in the terminal instead.
- `GROQ_API_KEY` — **optional last resort**, used when captions are missing or YouTube timedtext stays 429 after retries + yt-dlp subs. https://console.groq.com/keys

## Telegram setup (Windows)

Single-video delivery is plain text via Bot API `sendMessage` (no Markdown parse mode). Messages longer than ~4096 characters are split automatically. The scheduled daily job sends the **analyst brief** `.md` via `sendDocument` (caption like `Analyst brief YYYY-MM-DD`). The digest `.docx` / `.md` stay local and are not sent. `--no-telegram` writes files and prints to the terminal, and never calls Telegram.

1. In Telegram, open **@BotFather** → `/newbot` → follow the prompts. Copy the bot token.
2. Paste it into `.env` as `TELEGRAM_BOT_TOKEN=...` (same folder as `yt_summarize.py`; start from `env.example` if needed).
3. Open a chat with **your new bot** and send it any message (e.g. `hello`). Bots cannot message you first.
4. In a browser, open (replace `<TOKEN>` with that same token, no extra spaces):

   `https://api.telegram.org/bot<TOKEN>/getUpdates`

5. In the JSON, find `"chat":{"id": 123456789}` and copy that number into `.env` as `TELEGRAM_CHAT_ID=...`.
6. **Group instead of DM:** add the bot to the group, send a message in the group, then use `getUpdates` again. Group ids are usually **negative** (e.g. `-100123...`). For some groups you must promote the bot so it can read messages.
7. After saving `.env`, a later `--channels` run (without `--no-telegram`) sends **today’s digest `.docx`** when at least one video was newly summarized. Already-saved `.md` files are skipped, so a re-run with nothing new sends **no digest**. Rebuild from disk anytime with `--digest`. A single-video run still sends that one summary as text.

To confirm the bot works without summarizing YouTube, send one test via PowerShell after both values are set (do not paste the token into chat logs):

```powershell
python -c "from dotenv import load_dotenv; import os, requests; load_dotenv(); t=os.getenv('TELEGRAM_BOT_TOKEN','').strip(); c=os.getenv('TELEGRAM_CHAT_ID','').strip(); r=requests.post(f'https://api.telegram.org/bot{t}/sendMessage', data={'chat_id': c, 'text': 'yt-summarize Telegram test OK'}); print('ok' if r.ok else r.status_code)"
```

**ffmpeg** — only needed for the caption-less (Whisper) path. Most YouTube videos have auto-captions, so you can skip this until you hit one that doesn't:
```powershell
winget install Gyan.FFmpeg
```
Then open a new terminal so it's on PATH.

## Usage

```powershell
python yt_summarize.py "https://www.youtube.com/watch?v=VIDEO_ID"

python yt_summarize.py VIDEO_ID --no-telegram          # print instead of sending
python yt_summarize.py VIDEO_ID --model google/gemini-2.5-flash
python yt_summarize.py VIDEO_ID --lang hi              # prefer Hindi captions
python yt_summarize.py "https://www.youtube.com/@TheDuran" --days 1 --no-telegram
python yt_summarize.py --channels channels.txt --no-telegram   # print only (no Telegram)

# After TELEGRAM_* are set in .env — this is the delivery command:
python yt_summarize.py --channels channels.txt

# Rebuild digest from on-disk summaries (no re-summarize):
python yt_summarize.py --digest
python yt_summarize.py --digest --channels channels.txt --ist-yesterday
python yt_summarize.py --digest --date 2026-08-25
```

Ad-hoc channel mode looks back **1 UTC day** by default (`--days`). The **daily 7:00 a.m. job** uses the previous **IST calendar day** instead (`--ist-yesterday` / `--date YYYY-MM-DD`). Videos longer than **90 minutes** are skipped before captions/Whisper/OpenRouter (`--max-minutes` / `MAX_VIDEO_MINUTES`). Duration comes from yt-dlp metadata; if it is still unknown after a fetch, the video is not skipped.

Summaries are saved under `./summaries/<ChannelHandle>/` with the video id in the filename (so re-runs skip already-summarized videos). Point `--save-dir` at your Obsidian vault if you ever want it there.

The daily digest is one file per **IST content day**: `summaries/digest_YYYYMMDD.md` and `summaries/digest_YYYYMMDD.docx` (overwritten if that day’s files already exist). A 7:00 a.m. IST run on 26 Aug writes `digest_20260825.*` covering videos published 25 Aug 00:00–26 Aug 00:00 Asia/Kolkata. `--channels FILE` auto-builds and sends the digest only if **≥1** video was newly summarized in that run. `--digest` rebuilds from existing files even when nothing is new (optionally limited to `--channels FILE`). Per-video `.md` files are unchanged. Ad-hoc `--days N` without `--date` / `--ist-yesterday` still uses a UTC rolling window.

Pacing (env or CLI): `--caption-delay` / `CAPTION_DELAY_SECONDS` **before each caption fetch** in a channel batch (default **15s**, same as `REQUEST_DELAY_SECONDS`), `--channel-delay` between channels (default **15s**), `--max-retries` on HTTP 429. Caption timedtext 429s get **5 attempts** with **15s–2 min** backoff (not treated as “no captions”). If YouTube rate-limits captions, wait before rerunning the full batch — do not hammer timedtext. Omit `--no-telegram` when you want delivery; use `--no-telegram` to print only / skip Telegram. Re-runs skip videos that already have a local `.md`; those are not resent as individual Telegram messages. A `--channels` digest run also skips per-video Telegram. The scheduled job sends only the analyst brief `.md`, not the combined digest `.docx`.

## Analyst brief (Daily Digest → Obsidian)

Turns a `summaries/digest_YYYYMMDD.docx` into an Obsidian morning note. Own CLI — does not re-run YouTube extraction.

```powershell
.\.venv\Scripts\python.exe analyst_brief.py summaries/digest_20260825.docx
```

Writes `summaries/analyst-brief-YYYY-MM-DD.md` (same folder as the digest; same path on re-run). Uses `OPENROUTER_API_KEY` / `OPENROUTER_MODEL` from `.env`. Optional: `--model`, `--date YYYY-MM-DD`, `-o PATH`, `--telegram` (sendDocument the brief only).

Parse is generic (H2 source sections, not a hard-coded channel list). The LLM segments and enriches items; desks, YAML, and markdown are assembled in code.

## Daily 7:00 a.m. IST job

Windows Task Scheduler runs **`CR_workflow Daily Brief`** every day at **07:00 India Standard Time**.

**What it does** (`daily_run.py`, cwd `d:\CR_workflow`, interpreter `.venv\Scripts\python.exe`):

1. Lists `channels.txt` for videos published on the **previous IST calendar day** (midnight–midnight Asia/Kolkata). Example: 7:00 a.m. on 26 Aug covers 25 Aug 00:00 ≤ t < 26 Aug 00:00 IST — not a UTC rolling `--days 1`.
2. Summarizes new videos only (skip already-saved ids; skip >90 min). Sleeps **before** each caption fetch (default 15s). Timedtext 429 is retried per video, then yt-dlp subs, then optional Groq; one video’s 429 does not abort the batch.
3. If **≥1 new video**: build `digest_YYYYMMDD.md` + `.docx` for that IST content day (local only, **not** sent to Telegram), then `analyst-brief-YYYY-MM-DD.md` and Telegram `sendDocument` **only the brief**.
4. If **0 new videos**: skip digest, skip analyst brief, skip the brief file send. Exit **0**. Still upsert today’s `token_usage.csv` row (often 0). **No** failure Telegram.
5. If the Python job **exits non-zero** (API error, crash, Telegram send of the brief fails), send a **short Telegram text** ping that it failed (no secrets). “No new videos” is success.

Output filenames and the CSV `date` column use the **IST day covered** (yesterday IST), not the morning’s date. Logs use the **run-morning** IST date: `logs/daily_YYYYMMDD.log`.

### Power / sleep (overnight)

The task uses **Run only when user is logged on** (no Windows password stored in git or scripts) plus **WakeToRun**. Overnight:

- Leave the laptop **plugged into AC / charger**
- **Sleep is OK**; **do not shut down**
- **Do not log out** (screen lock is fine)
- In Windows, allow wake timers (the register command sets AC wake timers on `SCHEME_CURRENT` when it can)

### Register / re-register the task

```powershell
cd d:\CR_workflow
.\.venv\Scripts\python.exe daily_run.py --register-task
schtasks /Query /TN "CR_workflow Daily Brief" /V /FO LIST
```

`--register-task` overwrites the same task name, sets 07:00 IST (local 07:00 when the OS timezone is already `India Standard Time`; otherwise 01:30 UTC), and enables WakeToRun.

### Run now (do not wait until 7:00)

Does **not** change the scheduled time. Already-saved videos are skipped (no full re-summarize):

```powershell
.\.venv\Scripts\python.exe daily_run.py --dry-run
.\.venv\Scripts\python.exe daily_run.py --once
.\.venv\Scripts\python.exe daily_run.py --date 2026-08-25
.\.venv\Scripts\python.exe daily_run.py --once --no-telegram
```

### Token usage CSV

`d:\CR_workflow\token_usage.csv` — one row per IST content day. Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. A second run on the same IST day **adds** tokens into that row. Counts come from OpenRouter `usage.prompt_tokens` / `usage.completion_tokens`. USD is tokens × list price for `OPENROUTER_MODEL` (Haiku 4.5 default: **$1/M input, $5/M output**, overridable via `OPENROUTER_PRICE_IN_PER_M` / `OPENROUTER_PRICE_OUT_PER_M`). Groq is not logged.

```powershell
.\.venv\Scripts\python.exe test_token_usage.py
```

## Notes
- Single-video Telegram messages over 4096 chars are auto-split. The daily digest is one `sendDocument` of the `.docx`, not split text.
- Videos over 90 minutes are skipped by default. Shorter videos with long transcripts still use map-reduce. A large digest uses the same map-reduce idea if notes exceed one OpenRouter call.
- Model ids on OpenRouter change often — if the default 404s, pick a current one at https://openrouter.ai/models and set `OPENROUTER_MODEL`.
- If a video has **no captions** AND `GROQ_API_KEY` is blank, the script tells you (OpenRouter STT can still run if `OPENROUTER_API_KEY` is set). If YouTube **rate-limits** captions (429 / IpBlocked) and Groq is unset, that video fails with “YouTube rate-limited captions” — not “no captions.” Wait before a full rerun.
