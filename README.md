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
- `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` — for delivery (see **Telegram setup** below). Leave them blank to print summaries in the terminal instead.
- **Optional** `BLUETICKS_API_KEY` + `BLUETICKS_TO` — same analyst brief via Blueticks WhatsApp (see **[docs/OPERATIONS.md](docs/OPERATIONS.md)**). Missing key or empty `BLUETICKS_TO` skips WhatsApp; they do not fail the job.
- **Optional** `OPENROUTER_API_KEY` — fallback if Ollama is down, or set `LLM_BACKEND=openrouter`.
- **Optional Whisper:** point `WHISPER_PYTHON` at the existing Substack faster-whisper venv (see `env.example`), or `WHISPER_CLI` with `{input}` / `{output}`. Then `GROQ_API_KEY` / OpenRouter STT only if local Whisper fails.

Copy `env.example` to `.env` and fill values. Never commit `.env`.

## Telegram setup (Windows)

Single-video delivery is plain text via Bot API `sendMessage` (no Markdown parse mode). Messages longer than ~4096 characters are split automatically. The scheduled daily job sends the **analyst brief** `.docx` via Telegram `sendDocument` and, if Blueticks env is set, the same file as a WhatsApp document. The digest `.docx` / `.md` stay local and are not sent. `--no-telegram` writes files and prints to the terminal, and never calls Telegram or WhatsApp.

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

Pacing (env or CLI): `--caption-delay` / `CAPTION_DELAY_SECONDS` **before each caption fetch** in a channel batch (default **15s**, same as `REQUEST_DELAY_SECONDS`), `--channel-delay` between channels (default **15s**), `--max-retries` on HTTP 429. Caption timedtext 429s get **5 attempts** with **15s–2 min** backoff (not treated as “no captions”). If YouTube rate-limits captions, wait before rerunning the full batch — do not hammer timedtext. Omit `--no-telegram` when you want delivery; use `--no-telegram` to print only / skip Telegram. Re-runs skip videos that already have a local `.md`; those are not resent as individual Telegram messages. A `--channels` digest run also skips per-video Telegram. The scheduled job sends only the analyst brief `.docx`, not the combined digest `.docx`.

## Analyst brief (Daily Digest → Obsidian)

Turns a `summaries/digest_YYYYMMDD.docx` into an Obsidian morning note. Own CLI — does not re-run YouTube extraction.

```powershell
.\.venv\Scripts\python.exe analyst_brief.py summaries/digest_20260825.docx
```

Writes `summaries/analyst-brief-YYYY-MM-DD.docx` (same folder as the digest; same path on re-run; debug `.md` kept). Uses Ollama `qwen3.5:2b` by default (`OLLAMA_MODEL`). Optional: `--model`, `--date YYYY-MM-DD`, `-o PATH`, `--telegram` (sendDocument the brief `.docx` on Telegram, and WhatsApp via Blueticks if configured).

Parse is generic (H2 source sections, not a hard-coded channel list). The LLM segments and enriches items; desks, YAML, and markdown are assembled in code.

## Daily 7:00 a.m. IST job

Windows Task Scheduler runs **`CR_workflow Daily Brief`** every day at **07:00 India Standard Time**.

**What it does** (`daily_run.py`, cwd `d:\CR_workflow`, interpreter `.venv\Scripts\python.exe`):

1. Lists `channels.txt` (channels **and** playlists) for videos published in the previous **1 IST calendar day** (midnight–midnight Asia/Kolkata). Example: 7:00 a.m. on 26 Aug covers 25 Aug 00:00 ≤ t < 26 Aug 00:00 IST — not a UTC rolling window. Output filenames still use the content day (25 Aug).
2. **Phase 1:** captions only (no GPU). Sleeps **before** each caption fetch (default 15s). Timedtext 429 is retried per video, then yt-dlp subs. One video’s 429 does not abort the batch.
3. **Phase 2:** all queued Whisper jobs (local faster-whisper first), then **unload Whisper** so VRAM is free.
4. **Phase 3+:** Ollama summarize + digest + analyst brief (never overlapping Whisper GPU). Skip already-saved ids; skip >90 min.
5. If **≥1 new video**: build `digest_YYYYMMDD.md` + `.docx` (local only), then `analyst-brief-YYYY-MM-DD.docx` and send **only the brief** (Telegram `sendDocument`; Blueticks WhatsApp document if those keys are set).
6. If **0 new videos**: skip digest, skip analyst brief, skip the brief file send. Exit **0**. Still upsert today’s `token_usage.csv` row (often 0). **No** failure ping.
7. If the Python job **exits non-zero** (Ollama down with no fallback, crash, Telegram send of the brief fails), send a **short Telegram text** ping that it failed (no secrets). WhatsApp gets the same short ping if configured (best-effort). “No new videos” is success. A WhatsApp brief-send failure is logged and does **not** fail the job.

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

`d:\CR_workflow\token_usage.csv` — one row per IST content day. Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. A second run on the same IST day **adds** tokens into that row. Counts come from Ollama `prompt_eval_count` / `eval_count` (and OpenRouter `usage.*` if fallback ran). Local Ollama **usd_est delta is 0**. OpenRouter fallback still uses list prices (`OPENROUTER_PRICE_IN_PER_M` / `OPENROUTER_PRICE_OUT_PER_M`). Whisper is not logged.

```powershell
.\.venv\Scripts\python.exe test_token_usage.py
```

## Notes
- Single-video Telegram messages over 4096 chars are auto-split. The daily digest is one `sendDocument` of the `.docx`, not split text.
- Videos over 90 minutes are skipped by default. Shorter videos with long transcripts still use map-reduce (`OLLAMA_MAX_WORDS_SINGLE_PASS` default 20000 for local 2B). A large digest uses the same map-reduce idea if notes exceed one call.
- Keep Ollama running overnight (or accept OpenRouter fallback). Preflight fails clearly if Ollama is down and `OPENROUTER_API_KEY` is blank.
- If a video has **no captions** and no Whisper provider (local `WHISPER_PYTHON`/`WHISPER_CLI`, Groq, or OpenRouter STT), the script tells you. If YouTube **rate-limits** captions (429 / IpBlocked) and no STT provider is configured, that video fails with “YouTube rate-limited captions” — not “no captions.” Wait before a full rerun.
