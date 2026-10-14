# YouTube Summarizer

Terminal command that summarizes a YouTube video (concise TL;DR + key points) and posts it to Telegram.

**Pipeline:** captions (`youtube-transcript-api`, retry 429s) → yt-dlp `.vtt` subs → local faster-whisper (then optional Groq / OpenRouter STT) → Ollama `qwen3.5:2b` summary (OpenRouter optional fallback) → local `.md` (and Telegram for a single video). A `--channels` run that newly summarizes at least one video also builds a **daily digest** (markdown + Word). The scheduled job sends **only the analyst brief** to Telegram, not the digest. GPU is serialized: all captions, then all Whisper, then unload Whisper, then all Ollama.

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for the 7:00 a.m. IST flow and modules, **[docs/OPERATIONS.md](docs/OPERATIONS.md)** for how to run and schedule the job, and **[docs/ERROR_LOG.md](docs/ERROR_LOG.md)** for the debug journal. Runtime failures also append to `logs/errors.log` (tokens redacted); full job stdout stays in `logs/daily_YYYYMMDD.log`.

## Setup (Windows)

```powershell
# 1. Install Python deps
pip install -r requirements.txt

# 2. Create your config
copy env.example .env
notepad .env        # fill in the keys (see below)
```

**What you need:**
- **Ollama** running locally with `qwen3.5:2b` (`ollama serve` / the Windows app). Default `LLM_BACKEND=ollama`.
- `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` — deliver the analyst brief to the Telegram account for `TELEGRAM_RECIPIENT_PHONE` (default `+61452402793`). Resolve chat id with `python yt_summarize.py --resolve-telegram-chat`. Leave blank to print locally instead.
- **Optional** `OPENROUTER_API_KEY` — fallback if Ollama is down, or set `LLM_BACKEND=openrouter`.
- **Optional Whisper:** point `WHISPER_PYTHON` at the existing Substack faster-whisper venv (see `env.example`), or `WHISPER_CLI` with `{input}` / `{output}`. Then `GROQ_API_KEY` / OpenRouter STT only if local Whisper fails.

Copy `env.example` to `.env` and fill values. Never commit `.env`.

## Telegram setup (Windows)

Single-video delivery is plain text via Bot API `sendMessage` (no Markdown parse mode). Messages longer than ~4096 characters are split automatically. The scheduled daily job sends the **cleaned brief** `.pdf` via Telegram `sendDocument` to the chat bound for `TELEGRAM_RECIPIENT_PHONE` (default `+61452402793`). The digest `.docx` / `.md` stay local and are not sent. `--no-telegram` writes files and prints to the terminal, and never calls Telegram.

1. In Telegram, open **@BotFather** → `/newbot` → follow the prompts. Copy the bot token and note the bot username.
2. Paste the token into `.env` as `TELEGRAM_BOT_TOKEN=...` and keep `TELEGRAM_RECIPIENT_PHONE=+61452402793` as a label (not the API target).
3. **You do not need her phone.** Text her `https://t.me/<YourBotUsername>`. She opens it once and sends any message (e.g. `hello`). One-time, ~10 seconds. Bots cannot cold-message a phone number.
4. On your PC, resolve the chat id:

```powershell
python yt_summarize.py --resolve-telegram-chat
```

5. Copy **her** printed `chat_id` into `.env` as `TELEGRAM_CHAT_ID=...`.
6. **Alternative — shared group:** create a private Telegram group, add your sister and the bot, post once, re-run `--resolve-telegram-chat`, use the group’s (usually negative) chat_id. She never has to DM the bot.
7. After saving `.env`, the daily job sends **only** `summaries/cleaned-YYYY-MM-DD.pdf` via Telegram. Digest files stay local. `OPENROUTER_API_KEY` is required before that job starts.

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
python yt_summarize.py VIDEO_ID --model qwen3.5:2b
python yt_summarize.py VIDEO_ID --lang hi              # prefer Hindi captions
python yt_summarize.py "https://www.youtube.com/@TheDuran" --days 1 --no-telegram
python yt_summarize.py "https://www.youtube.com/playlist?list=PLAYLIST_ID" --days 1 --no-telegram
python yt_summarize.py --channels channels.txt --no-telegram   # print only (no Telegram)

# After TELEGRAM_* are set in .env — this is the delivery command:
python yt_summarize.py --channels channels.txt

# Rebuild digest from on-disk summaries (no re-summarize):
python yt_summarize.py --digest
python yt_summarize.py --digest --channels channels.txt --ist-yesterday
python yt_summarize.py --digest --date 2026-08-25
```

The lookback is **1 day** by default (`--days`). Ad-hoc channel/playlist mode makes that a UTC rolling window; the **daily 7:00 a.m. job** makes it the last **1 IST calendar day** (`--ist-yesterday` / `--date YYYY-MM-DD`), i.e. 25 Aug 00:00 ≤ t < 26 Aug 00:00 Asia/Kolkata for a 26 Aug run. `--days N` overrides both. Videos longer than **90 minutes** are skipped before captions/Whisper/LLM (`--max-minutes` / `MAX_VIDEO_MINUTES`). Duration comes from yt-dlp metadata; if it is still unknown after a fetch, the video is not skipped.

Summaries are saved under `./summaries/<ChannelHandle>/` with the video id in the filename (so re-runs skip already-summarized videos). Point `--save-dir` at your Obsidian vault if you ever want it there.

### Playlists

`channels.txt` accepts a playlist URL (`https://www.youtube.com/playlist?list=ID`) alongside channel handles. A watch URL that merely carries `&list=...` is still treated as a **single video**.

- Entries are listed with yt-dlp straight from the playlist URL, capped at `CHANNEL_INSPECT_LIMIT` (default 40). Playlists are in curator order rather than newest-first, so every inspected entry is date-checked instead of stopping at the first old one.
- The **same upload-date filter as channels** applies: a video counts only if it was *published* inside the window. A playlist whose videos are older contributes **zero** videos — being added to the playlist recently does not qualify.
- Summaries go to `summaries/<Playlist Title>/` (the real yt-dlp playlist title, sanitized). If the title cannot be fetched, the playlist **id** is used as the folder name and a warning is logged. The folder also holds a `.playlist.json` marker so digest-only runs can find it without calling yt-dlp.
- That folder name is the source/section label in the digest and the analyst brief, even though the videos come from different uploading channels.
- If a video appears in both the playlist and one of the channels, it is summarized **once**: whichever source is processed first in the run wins, and the skip is logged. Already-saved video ids are skipped across all source folders, not just the current one.

The daily digest is one file per **IST content day**: `summaries/digest_YYYYMMDD.md` and `summaries/digest_YYYYMMDD.docx` (overwritten if that day’s files already exist). A 7:00 a.m. IST run on 26 Aug writes `digest_20260825.*` covering videos published 25 Aug 00:00–26 Aug 00:00 Asia/Kolkata (the digest picks up per-video files stamped with any day the window covers, which is just 25 Aug at the 1-day default). `--channels FILE` auto-builds and sends the digest only if **≥1** video was newly summarized in that run. `--digest` rebuilds from existing files even when nothing is new (optionally limited to `--channels FILE`). Per-video `.md` files are unchanged. Ad-hoc `--days N` without `--date` / `--ist-yesterday` still uses a UTC rolling window.

Pacing (env or CLI): `--caption-delay` / `CAPTION_DELAY_SECONDS` **before each caption fetch** in a channel batch (default **15s**, same as `REQUEST_DELAY_SECONDS`), `--channel-delay` between channels (default **15s**), `--max-retries` on HTTP 429. Caption timedtext 429s get **5 attempts** with **15s–2 min** backoff (not treated as “no captions”). If YouTube rate-limits captions, wait before rerunning the full batch — do not hammer timedtext. Omit `--no-telegram` when you want delivery; use `--no-telegram` to print only / skip Telegram. Re-runs skip videos that already have a local `.md`; those are not resent as individual Telegram messages. A `--channels` digest run also skips per-video Telegram. The scheduled job sends only the cleaned brief `.pdf`, not the combined digest `.docx`.

## Analyst brief (Daily Digest → Obsidian)

Turns a `summaries/digest_YYYYMMDD.docx` into an Obsidian morning note. Own CLI — does not re-run YouTube extraction.

```powershell
.\.venv\Scripts\python.exe analyst_brief.py summaries/digest_20260825.docx
```

Writes `summaries/analyst-brief-YYYY-MM-DD.docx` (same folder as the digest; same path on re-run; debug `.md` kept). Uses Ollama `qwen3.5:2b` by default (`OLLAMA_MODEL`). Optional: `--model`, `--date YYYY-MM-DD`, `-o PATH`, `--telegram` (sendDocument the brief `.docx` on Telegram).

Parse is generic (H2 source sections, not a hard-coded channel list). The LLM segments and enriches items; desks, YAML, and markdown are assembled in code.

## Daily 7:00 a.m. IST job

Windows Task Scheduler runs **`CR_workflow Daily Brief`** every day at **07:00 India Standard Time**.

**What it does** (`daily_run.py`, cwd `d:\CR_workflow`, interpreter `.venv\Scripts\python.exe`):

1. Lists `channels.txt` (channels **and** playlists) for videos published in the previous **1 IST calendar day** (midnight–midnight Asia/Kolkata). Example: 7:00 a.m. on 26 Aug covers 25 Aug 00:00 ≤ t < 26 Aug 00:00 IST — not a UTC rolling window. Output filenames still use the content day (25 Aug).
2. **Phase 1:** captions only (no GPU). Sleeps **before** each caption fetch (default 15s). Timedtext 429 is retried per video, then yt-dlp subs. One video’s 429 does not abort the batch.
3. **Phase 2:** all queued Whisper jobs (local faster-whisper first), then **unload Whisper** so VRAM is free.
4. **Phase 3+:** Ollama summarize + digest (never overlapping Whisper GPU). Skip already-saved ids; skip >90 min.
5. If that content day already has YouTube summary files, skip yt-dlp (no new listing, dates, captions, or audio) and build `digest_YYYYMMDD.md` + `.docx` from those files, then `cleaned-YYYY-MM-DD.pdf` and send **only that PDF** via Telegram `sendDocument`. A day with no summary files still lists YouTube once. The docx is kept beside the PDF.
6. If the day has **no** YouTube summary files after listing: skip digest, skip the cleaned brief, skip the file send. Exit **0**. Still upsert today’s `token_usage.csv` row (often 0). **No** failure ping. Tweets alone do not open the deck.
7. If the Python job **exits non-zero** (Ollama down with no fallback, crash, Telegram send of the brief fails), send a **short Telegram text** ping that it failed (no secrets). An empty YouTube day is success.

Output filenames and the CSV `date` column use the **content day** (yesterday IST — the 1-day lookback window), not the morning’s date. Logs use the **run-morning** IST date: `logs/daily_YYYYMMDD.log`.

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

`d:\CR_workflow\token_usage.csv` — one row per IST content day. Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. A second run on the same IST day **adds** tokens into that row. Counts come from Ollama `prompt_eval_count` / `eval_count` and OpenRouter `usage.*` (cleaned brief and any fallback). Local Ollama **usd_est delta is 0**. OpenRouter calls use per-slug list prices (cleaned brief default `qwen/qwen3.5-flash-02-23`); unknown slugs fall back to `OPENROUTER_PRICE_*`. Local Forge images are free and not logged. Whisper is not logged.

```powershell
.\.venv\Scripts\python.exe test_token_usage.py
```

## Notes
- Single-video Telegram messages over 4096 chars are auto-split. The daily job sends one `sendDocument` of `cleaned-YYYY-MM-DD.pdf`.
- Videos over 90 minutes are skipped by default. Shorter videos with long transcripts still use map-reduce (`OLLAMA_MAX_WORDS_SINGLE_PASS` default 20000 for local 2B). A large digest uses the same map-reduce idea if notes exceed one call.
- Keep Ollama running overnight (or accept OpenRouter fallback). Preflight fails clearly if Ollama is down and `OPENROUTER_API_KEY` is blank.
- If a video has **no captions** and no Whisper provider (local `WHISPER_PYTHON`/`WHISPER_CLI`, Groq, or OpenRouter STT), the script tells you. If YouTube **rate-limits** captions (429 / IpBlocked) and no STT provider is configured, that video fails with “YouTube rate-limited captions” — not “no captions.” Wait before a full rerun.
