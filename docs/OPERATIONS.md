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
| `.\.venv\Scripts\python.exe daily_run.py --dry-run` | Print the 1-day IST window and output paths; no YouTube, Ollama, OpenRouter, Telegram, WhatsApp, or CSV write |
| `.\.venv\Scripts\python.exe daily_run.py --once` | Full job now (does not change the Scheduled Task time) |
| `.\.venv\Scripts\python.exe daily_run.py --date 2026-08-25` | Same stack for a specific IST content day |
| `.\.venv\Scripts\python.exe daily_run.py --once --no-telegram` | Write files; skip brief send (Telegram and WhatsApp) and failure pings |
| `.\.venv\Scripts\python.exe yt_summarize.py VIDEO_ID --no-telegram` | One video, print locally |
| `.\.venv\Scripts\python.exe yt_summarize.py --channels channels.txt --no-telegram` | Channel + playlist pass (1-day lookback); digest local if anything new |
| `.\.venv\Scripts\python.exe test_playlists.py` | Playlist detection/listing/foldering + dedupe unit tests (mocked yt-dlp) |
| `.\.venv\Scripts\python.exe tweet_pull.py --date 2026-08-25` | X desk only: last_tweets → `summaries/X desk/20260825_tweets.md` |
| `.\.venv\Scripts\python.exe test_tweet_pull.py` | Tweet list/window/classify/cap/digest unit tests (mocked HTTP) |
| `.\.venv\Scripts\python.exe yt_summarize.py --digest --date 2026-08-25` | Rebuild digest from on-disk summaries |
| `.\.venv\Scripts\python.exe analyst_brief.py summaries\digest_20260825.docx` | Brief only (no YouTube) |
| `.\.venv\Scripts\python.exe test_token_usage.py` | IST window + CSV unit tests |
| `.\.venv\Scripts\python.exe test_captions.py` | Caption 429 vs missing-track classification; Whisper provider order |
| `.\.venv\Scripts\python.exe test_error_log.py` | Redaction + stub/recovered unit tests |
| `.\.venv\Scripts\python.exe test_whatsapp_send.py` | Blueticks WhatsApp document/text send (mocked HTTP, no live send) |
| `.\.venv\Scripts\python.exe test_llm_client.py` | Mocked Ollama chat, JSON format, preflight without fallback key |
| `.\.venv\Scripts\python.exe test_ytdlp_cookies.py` | yt-dlp `--cookies` / `--cookies-from-browser` env wiring (no network) |

Already-saved per-video `.md` files are skipped (no re-summarize). Do not re-run a full channel scrape or digest/brief just to inspect docs. After a YouTube **429 / IpBlocked** on captions, **wait** (tens of minutes to hours) before rerunning the 14-video job — a tight rerun makes the block worse.

## YouTube cookies (yt-dlp bot check / DPAPI)

The 7:00 a.m. job lists `channels.txt` with yt-dlp. YouTube may reject a logged-out IP with **Sign in to confirm you're not a bot** (the log snippet *effectively exporting YouTube cookies* is usually yt-dlp's own help text, not proof cookies were used).

`--cookies-from-browser edge` (or Chrome) often then fails with **Failed to decrypt with DPAPI** ([yt-dlp #10927](https://github.com/yt-dlp/yt-dlp/issues/10927)). Chromium encrypts cookies with Windows DPAPI / app-bound encryption. Cursor, Task Scheduler, and other processes usually cannot unwrap that.

`YTDLP_COOKIES_FILE` is already wired into `_run_yt_dlp` (listing, dates, duration, subtitles, audio). `cookies.txt` is gitignored. **File wins over browser** if both env vars are set — comment out or remove `YTDLP_COOKIES_FROM_BROWSER` anyway so 7:00 a.m. never touches DPAPI. The Scheduled Task reads `.env` automatically; no `--register-task` after changing the var. Never commit or paste cookie values.

### Recommended: Netscape `cookies.txt`

1. Sign into [youtube.com](https://www.youtube.com) in Edge (or Chrome).
2. Install a **local** cookie-export extension yourself (e.g. **Get cookies.txt LOCALLY**). Do not download a cookies file from the internet; do not paste cookie values into chat.
3. Export Netscape format and save as `D:\CR_workflow\cookies.txt`.
4. In `.env` set `YTDLP_COOKIES_FILE=cookies.txt` and **comment out or remove** `YTDLP_COOKIES_FROM_BROWSER`.
5. Close the browser. Confirm `cookies.txt` is not staged for git.

### Alternatives

- Firefox + `YTDLP_COOKIES_FROM_BROWSER=firefox` (often no DPAPI).
- If you insist on `--cookies-from-browser`, run `--once` from an interactive PowerShell as the same Windows user who is signed into Edge (here: `rizwa`), with Edge closed.
- Update yt-dlp (`.\.venv\Scripts\python.exe -m yt_dlp -U`); Chromium cookie encryption keeps changing. Optionally `YTDLP_SLEEP_REQUESTS=1` if it still bot-checks.

## GPU phases (RTX 3050 4GB)

Never run Whisper and Ollama on the GPU at the same time.

0. **Preflight** — `GET /api/tags` must list `qwen3.5:2b`. If Ollama is down and `OPENROUTER_API_KEY` is blank, the job fails immediately (no YouTube scrape). Whisper CLI is optional (warn only).
1. **Captions** — all videos, no GPU.
2. **Whisper** — queued local faster-whisper jobs only, then unload (subprocess exit).
3. **Ollama** — per-video summarize, then X desk tweets (`TWEET_SYSTEM`), then digest / analyst brief (digest only if YouTube newly_summarized ≥ 1).

Keep the Ollama Windows app / `ollama serve` running overnight. Laptop AC + logged-on policy is unchanged.

On the RTX 3050 Laptop (4GB VRAM), send explicit Ollama `options`: `OLLAMA_NUM_CTX` (default **24576**) and `OLLAMA_NUM_GPU` (default **99** — full offload for qwen3.5:2b). `ollama ps` PROCESSOR % is **VRAM vs RAM**, not a utilization slider and not exactly layer %. Local summaries single-pass up to ~20k words at that ctx. Chat requests set `think: false` by default so Qwen3.5 returns `message.content`. `OLLAMA_THINK=true` is summaries-only; JSON/brief calls always send `think: false` because CoT empties `content` and breaks `format=json`. Empty content with think on retries once with think off.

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

If **zero YouTube videos** are newly summarized (`newly_summarized < 1`): skip digest, skip analyst brief, skip the brief file send. Exit **0**. Still upsert today’s `token_usage.csv` row (often 0). **No** failure ping. “No new videos” is success.

This skip does **not** look at tweets. If YouTube is empty but `tweet_pull` found posts, the job still **writes** `summaries/X desk/YYYYMMDD_tweets.md` and still **skips** digest / brief / Telegram. Tweets alone never open the digest path.

## X desk (tweets)

After the YouTube channel pass and **before** digest, `daily_run` calls `tweet_pull.run_for_content_day` (same functions as the standalone CLI).

- **Window:** the same IST content-day midnight window as YouTube (`ist_content_window`).
- **Handles:** `tweets.txt` (comments with `#`; one handle or x.com / twitter.com URL per line).
- **Kept:** originals + quote tweets. Replies and retweets are dropped. No thread walk. No language filter. Text only (no likes/RTs/views, no image alt, no expanded URLs).
- **Cap:** 20 in-window originals+quotes per handle, or stop when pages fall before the window.
- **Output:** one combined file `summaries/X desk/YYYYMMDD_tweets.md`. Digest H2 is `## X desk` (SOURCE line `X desk`). Zero kept tweets → **do not** write a file. Re-runs skip if that day’s file already exists.
- **Prompt:** `TWEET_SYSTEM` on `qwen3.5:2b` (not `FINAL_SYSTEM`). Same TL;DR / Key points / Tags / Entities shape so digest ingest works.
- **Key:** `TWITTERAPI_IO_KEY` in `.env` only (empty placeholder in `env.example`). Missing key **fails the job** (nonzero). Per-handle HTTP 401/429: backoff and continue other handles.
- **Standalone:** `.\.venv\Scripts\python.exe tweet_pull.py --date YYYY-MM-DD` (default: IST yesterday).

Add a handle by appending a line to `tweets.txt`. Do not put the API key in git or logs.

## Failure ping

If the Python job **exits non-zero** (API error, crash, Telegram `sendDocument` of the brief fails), send a **short text** ping that it failed. The ping includes the content day, a redacted detail snippet, and the `logs/daily_*.log` name. It never includes API keys, bot tokens, chat ids, or Blueticks keys.

Telegram is the primary ping. If Blueticks env is set (`BLUETICKS_API_KEY` and `BLUETICKS_TO`), the same short text is also sent as a WhatsApp message (best-effort; a WhatsApp ping failure does not change the exit code).

`--no-telegram` skips both the brief file send (Telegram and WhatsApp) and failure pings.

A **WhatsApp-only** failure sending the brief file is logged (`logs/errors.log` + the daily log) and the job **continues** (YouTube / X / Telegram success is kept).

## WhatsApp (Blueticks, analyst brief)

The daily job sends the same `summaries/analyst-brief-YYYY-MM-DD.docx` that Telegram already `sendDocument`s. Implementation is the **Blueticks REST API** (`whatsapp_send.py`): `POST https://api.blueticks.co/v1/scheduled-messages/{chatId}` with the brief as a document (`mediaBase64`). `mediaUrl` is not used (the file is local). Transient document failures (timeout, 5xx, connection errors, Blueticks `success: false` / no WhatsApp engine) retry **3 times** with a **10-minute** gap (4 attempts total; first success stops remaining retries). Wait is `WHATSAPP_RETRY_DELAY_SEC` (default 600). **4xx** is not retried: the job falls back to a **text** message truncated to ~3500 characters, plus a note that the full file is on disk. Telegram is unchanged (single send). No whatsapp-web.js scrape.

**Env** (empty placeholders in `env.example`; real values only in `.env`, never commit):

- `BLUETICKS_API_KEY` — Bearer key from the Blueticks dashboard
- `BLUETICKS_TO` — live default Australia E.164 `+61452402793` (in `.env` only)
- `BLUETICKS_TO_OVERRIDE` / `BLUETICKS_TO_OVERRIDE_DATE` — optional one-day IST-date pin; both must be set or they are ignored. Leave empty so every morning uses `BLUETICKS_TO`.
- `WHATSAPP_RETRY_DELAY_SEC` — seconds between document retries (default 600)

Missing key **or empty `BLUETICKS_TO`**: **skip send, log, do not fail the job**. The job does not guess a number. Keys present but API errors: log, do not fail the job. YouTube / X / Telegram success is kept.

Set `BLUETICKS_TO=+61452402793` in `.env` before expecting a live send. Logs print `to=...2793` (last 4 only).

### Browser extension + WhatsApp Web (honest limit)

Blueticks sends through **your personal WhatsApp**, not a Meta Cloud API business number. For many accounts that means:

1. The **Blueticks browser extension** installed and connected
2. An **active WhatsApp Web session** (tab open; browser/machine awake)

The 7:00 a.m. Scheduled Task can therefore skip or fail WhatsApp if the laptop is asleep or WhatsApp Web is closed. Telegram still sends. A Blueticks Pro **offline Gateway** (if you subscribe to it) can send without the browser; this repo does not configure that.

Never put `BLUETICKS_API_KEY` in git, logs, or chat. `error_log` redacts it (and `BLUETICKS_TO`). Rotate the key if it was ever pasted into chat.

## `token_usage.csv`

Path: `d:\CR_workflow\token_usage.csv`. One row per IST **content** day (the day the 7:00 a.m. job covers, i.e. yesterday IST). Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. A second run on the same day **adds** tokens. Ollama counts tokens with **usd_est 0**. OpenRouter fallback tokens still estimate USD. Whisper is not logged.

## Logs

| File | What |
| --- | --- |
| `logs/daily_YYYYMMDD.log` | Full job stdout/stderr for that **run-morning** IST date (tee from `daily_run`) |
| `logs/errors.log` | Append-only runtime errors: uncaught exceptions, failed Telegram send of the brief, failed WhatsApp send of the brief, LLM hard failures. Secrets redacted. |
| `docs/ERROR_LOG.md` | Human journal (newest first). Scripts add **open stubs** on job failure; successful `daily_run` marks the latest `daily_run` open stub **recovered**. Full RCA is written when debugging. |

`logs/` gitignores log contents; keep `.gitignore` itself.

## `.env` keys (names only)

Copy `env.example` to `.env`. Values never belong in logs, git, or chat.

**Required for summarization / brief**

- Ollama running with `OLLAMA_MODEL` (default `qwen3.5:2b`)
- `LLM_BACKEND` (optional; default `ollama`)

**Optional OpenRouter fallback**

- `OPENROUTER_API_KEY` — only if Ollama is down or `LLM_BACKEND=openrouter`
- `OPENROUTER_MODEL` (optional; default `anthropic/claude-haiku-4.5`)

**X / twitterapi.io (required for tweet pull)**

- `TWITTERAPI_IO_KEY` — daily job **fails** if blank. Put the value in `.env` only.

**Telegram (delivery + failure ping)**

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

**WhatsApp / Blueticks (same analyst brief; optional)**

- `BLUETICKS_API_KEY`
- `BLUETICKS_TO` — live default Australia E.164 `+61452402793`

Missing key or empty `BLUETICKS_TO` skips that send only. See **WhatsApp (Blueticks)** above. Many accounts also need the browser extension + WhatsApp Web session.

**Whisper fallback (last resort)**

- `WHISPER_PYTHON` — existing faster-whisper interpreter (Substack archiver venv on this laptop)
- `WHISPER_CLI` — optional command with `{input}` and `{output}`
- `WHISPER_MODEL` (default `large-v3-turbo`), `WHISPER_COMPUTE_TYPE` (default `int8_float16`)
- `GROQ_API_KEY` — optional after local Whisper fails, or when local is unset. If unset on a 429 and local Whisper is also unset, that video is skipped with “YouTube rate-limited captions” (batch continues).
- `GROQ_WHISPER_MODEL`

**Optional yt-dlp cookies (YouTube bot check / Windows DPAPI)**

- `YTDLP_COOKIES_FILE` — **recommended.** Local Netscape `cookies.txt` (gitignored; never commit). Wins over the browser var so 7:00 a.m. never decrypts Chromium cookies.
- `YTDLP_COOKIES_FROM_BROWSER` — `firefox` (often no DPAPI), or `edge` / `chrome` only from an interactive session as the same user. Close the browser first. Task Scheduler / Cursor often hit `Failed to decrypt with DPAPI`.
- `YTDLP_SLEEP_REQUESTS` — optional seconds between yt-dlp HTTP requests (e.g. `1`) if cookies still get bot-checked.

**Optional tuning (see `env.example`)**

- `OLLAMA_NUM_CTX` (default **24576**), `OLLAMA_NUM_GPU` (default **99**), `OLLAMA_THINK` (default off; summaries only)
- `MAX_WORDS_SINGLE_PASS` (cloud, default **14000**), `OLLAMA_MAX_WORDS_SINGLE_PASS` (default **20000**), `AUDIO_SEGMENT_SECONDS`
- `REQUEST_DELAY_SECONDS` (default **15**), `CAPTION_DELAY_SECONDS` (default same; sleep **before** each caption API in a channel batch), `CHANNEL_DELAY_SECONDS` (default **15**), `MAX_RETRIES`, `CAPTION_MAX_RETRIES` (default **4** → 5 timedtext attempts), `CAPTION_BACKOFF_MIN_SECONDS` / `CAPTION_BACKOFF_MAX_SECONDS` (15s–120s), `CHANNEL_INSPECT_LIMIT`
- `MAX_VIDEO_MINUTES`
- `OPENROUTER_PRICE_IN_PER_M`, `OPENROUTER_PRICE_OUT_PER_M`
