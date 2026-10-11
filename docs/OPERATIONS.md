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
| `.\.venv\Scripts\python.exe daily_run.py --dry-run` | Print the 1-day IST window and output paths; no YouTube, Ollama, OpenRouter, Telegram, or CSV write |
| `.\.venv\Scripts\python.exe daily_run.py --once` | Full job now (does not change the Scheduled Task time) |
| `.\.venv\Scripts\python.exe daily_run.py --date 2026-08-25` | Same stack for a specific IST content day |
| `.\.venv\Scripts\python.exe daily_run.py --once --no-telegram` | Write files; skip brief send and failure pings |
| `.\.venv\Scripts\python.exe yt_summarize.py VIDEO_ID --no-telegram` | One video, print locally |
| `.\.venv\Scripts\python.exe yt_summarize.py --channels channels.txt --no-telegram` | Channel + playlist pass (1-day lookback); digest local if anything new |
| `.\.venv\Scripts\python.exe test_playlists.py` | Playlist detection/listing/foldering + dedupe unit tests (mocked yt-dlp) |
| `.\.venv\Scripts\python.exe tweet_pull.py --date 2026-08-25` | X desk only: last_tweets → `summaries/X desk/20260825_tweets.md` |
| `.\.venv\Scripts\python.exe test_tweet_pull.py` | Tweet list/window/classify/cap/digest unit tests (mocked HTTP) |
| `.\.venv\Scripts\python.exe yt_summarize.py --digest --date 2026-08-25` | Rebuild digest from on-disk summaries |
| `.\.venv\Scripts\python.exe cleaned_brief.py summaries\digest_20260825.docx` | Cleaned `.pdf` (docx kept beside it; no YouTube). Word converts it. Starts Forge if port 7860 is closed. OpenRouter only if `CLEANED_BRIEF_ENRICH=1` |
| `.\.venv\Scripts\python.exe analyst_brief.py summaries\digest_20260825.docx` | Older Word brief (not used by the 7:00 a.m. job) |
| `.\.venv\Scripts\python.exe test_token_usage.py` | IST window + CSV unit tests |
| `.\.venv\Scripts\python.exe test_captions.py` | Caption 429 vs missing-track classification; Whisper provider order |
| `.\.venv\Scripts\python.exe test_error_log.py` | Redaction + stub/recovered unit tests |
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
- Update yt-dlp (`.\.venv\Scripts\python.exe -m yt_dlp -U`); Chromium cookie encryption keeps changing. Unset `YTDLP_SLEEP_REQUESTS` already waits 5s between yt-dlp HTTP calls; raise it if a longer `channels.txt` still bot-checks.

## GPU phases (RTX 3050 4GB)

Never run Whisper, Ollama, and the Forge checkpoint on the GPU at the same time.

0. **Preflight** — `GET /api/tags` must list `qwen3.5:2b`. If Ollama is down and `OPENROUTER_API_KEY` is blank, the job fails immediately (no YouTube scrape). Whisper CLI is optional (warn only). Forge: probe `FORGE_URL` (default `http://127.0.0.1:7860`) at `/sdapi/v1/sd-models`. A closed port starts `FORGE_BAT` (`D:\stable-diffusion-webui-forge\webui-user.bat`) and waits up to 3 minutes, then `POST /sdapi/v1/unload-checkpoint` so the weights leave VRAM. HTTP 404 means the UI is up without `--api`; the job does not start a second Forge. `webui-user.bat` needs `set COMMANDLINE_ARGS=--xformers --always-low-vram --api` (no `--autolaunch`). A failed Forge start is a warning only — the text brief still sends.
1. **Captions** — all videos, no GPU.
2. **Whisper** — queued local faster-whisper jobs only, then unload (subprocess exit).
3. **Ollama** — per-video summarize, then X desk tweets (`TWEET_SYSTEM`), then digest (digest only if YouTube newly_summarized ≥ 1).
4. **Unload Ollama** (`keep_alive=0`), then cleaned brief: **one Word section per digest video**, using that video’s own title, TL;DR, and key points (not a model rewrite that drops channels). Dark phone page (5.5 in wide, large type): navy `#051C2C` title bands, accent `#00A3E0`, So-what fill `#0C3344`, gold `#FFD166` on estimated phrases. The photo sits full width under the title. The image step calls Forge again and requests one 512×512 stock photo per video. The look follows the source section: ThePrint uses an architectural photo (duotone poster when the item is a protest), Looking for Black Swans and The Duran use a war-room still life, Mario Nawfal uses cinematic dusk, ClearValue Tax uses a data-mood abstract, The Burning Archive uses an archival photo, and anything else uses a muted editorial photo. War-room, duotone, and data-mood load DreamShaper; the photo styles load Realistic Vision. People and their names are removed from the prompt, and the negative prompt blocks faces, lettering, flags, insignia, and gore. Both `.safetensors` files have to be in `models\Stable-diffusion`. Item headings are kept with the paragraph under them. A direct `cleaned_brief.py` run starts `webui-user.bat` itself when port 7860 is closed. A failed image drops that picture only and is logged. Set `CLEANED_BRIEF_ENRICH=1` to let `CLEANED_BRIEF_MODEL` add So-what lines without removing digest text.

Keep the Ollama Windows app / `ollama serve` running overnight. Forge can stay up with the checkpoint unloaded, or the job will cold-start `webui-user.bat`. That bat must include `--api` or the picture step sees HTTP 404 and ships the text deck. Leave `--autolaunch` off. Keep numpy at 1.26.2 in the Forge venv. Laptop AC + logged-on policy is unchanged.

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

If **zero YouTube videos** are newly summarized (`newly_summarized < 1`): skip digest, skip the cleaned brief, skip the file send. Exit **0**. Still upsert today’s `token_usage.csv` row (often 0). **No** failure ping. “No new videos” is success.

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

If the Python job **exits non-zero** (API error, crash, Telegram `sendDocument` of the brief fails), send a **short text** ping that it failed. The ping includes the content day, a redacted detail snippet, and the `logs/daily_*.log` name. It never includes API keys, bot tokens, or chat ids.

`--no-telegram` skips both the brief file send and the failure ping.

## `token_usage.csv`

Path: `d:\CR_workflow\token_usage.csv`. One row per IST **content** day (the day the 7:00 a.m. job covers, i.e. yesterday IST). Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. A second run on the same day **adds** tokens. Ollama counts tokens with **usd_est 0**. OpenRouter fallback tokens still estimate USD. Whisper is not logged.

## Logs

| File | What |
| --- | --- |
| `logs/daily_YYYYMMDD.log` | Full job stdout/stderr for that **run-morning** IST date (tee from `daily_run`) |
| `logs/errors.log` | Append-only runtime errors: uncaught exceptions, failed Telegram send of the brief, LLM hard failures. Secrets redacted. |
| `docs/ERROR_LOG.md` | Human journal (newest first). Scripts add **open stubs** on job failure; successful `daily_run` marks the latest `daily_run` open stub **recovered**. Full RCA is written when debugging. |

`logs/` gitignores log contents; keep `.gitignore` itself.

## `.env` keys (names only)

Copy `env.example` to `.env`. Values never belong in logs, git, or chat.

**Required for summarization / brief**

- Ollama running with `OLLAMA_MODEL` (default `qwen3.5:2b`)
- `LLM_BACKEND` (optional; default `ollama`)

**Optional OpenRouter fallback**

- `OPENROUTER_API_KEY` — required before the morning job starts. The cleaned brief (`cleaned-YYYY-MM-DD.pdf`) calls OpenRouter only when `CLEANED_BRIEF_ENRICH=1`. Also the fallback if Ollama is down or `LLM_BACKEND=openrouter`.
- `OPENROUTER_MODEL` (optional; default `anthropic/claude-haiku-5.5`)
- `CLEANED_BRIEF_MODEL` (optional; default `qwen/qwen3.5-flash-02-23`) — optional enrich on the cleaned `.docx` only ($0.065 / $0.26 per 1M)

**Local Forge images (cleaned brief)**

- `FORGE_URL` (default `http://127.0.0.1:7860`)
- `FORGE_BAT` (default `D:\stable-diffusion-webui-forge\webui-user.bat`) — Phase 0 and `cleaned_brief.py` start this when the port is closed. `COMMANDLINE_ARGS` must include `--api`
- `FORGE_CHECKPOINT` (default `dreamshaper`) — substring of the model Forge should load before the first image
- `FORGE_WAIT_SECONDS` (default 180), `FORGE_IMAGE_TIMEOUT` (default 180). The first image loads the checkpoint, so the image timeout matches the cold-start wait.

**X / twitterapi.io (required for tweet pull)**

- `TWITTERAPI_IO_KEY` — daily job **fails** if blank. Put the value in `.env` only.

**Telegram only (delivery + failure ping) — no WhatsApp**

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID` (numeric; resolve with `python yt_summarize.py --resolve-telegram-chat`)
- `TELEGRAM_RECIPIENT_PHONE` (default `+61452402793` — intended human; not used as chat_id)

**Whisper fallback (last resort)**

- `WHISPER_PYTHON` — existing faster-whisper interpreter (Substack archiver venv on this laptop)
- `WHISPER_CLI` — optional command with `{input}` and `{output}`
- `WHISPER_MODEL` (default `large-v3-turbo`), `WHISPER_COMPUTE_TYPE` (default `int8_float16`)
- `GROQ_API_KEY` — optional after local Whisper fails, or when local is unset. If unset on a 429 and local Whisper is also unset, that video is skipped with “YouTube rate-limited captions” (batch continues).
- `GROQ_WHISPER_MODEL`

**Optional yt-dlp cookies (YouTube bot check / Windows DPAPI)**

- `YTDLP_COOKIES_FILE` — **recommended.** Local Netscape `cookies.txt` (gitignored; never commit). Wins over the browser var so 7:00 a.m. never decrypts Chromium cookies.
- `YTDLP_COOKIES_FROM_BROWSER` — `firefox` (often no DPAPI), or `edge` / `chrome` only from an interactive session as the same user. Close the browser first. Task Scheduler / Cursor often hit `Failed to decrypt with DPAPI`.
- `YTDLP_SLEEP_REQUESTS` — seconds yt-dlp waits between its own HTTP requests. Unset uses **5**. Set `0` to disable.
- `YTDLP_DATE_BATCH_DELAY_SECONDS` — pause before each upload-date batch (10 videos). Unset uses **5**. Set `0` to disable. Sits on top of `CHANNEL_DELAY_SECONDS` between sources.

**Optional tuning (see `env.example`)**

- `OLLAMA_NUM_CTX` (default **24576**), `OLLAMA_NUM_GPU` (default **99**), `OLLAMA_THINK` (default off; summaries only)
- `MAX_WORDS_SINGLE_PASS` (cloud, default **14000**), `OLLAMA_MAX_WORDS_SINGLE_PASS` (default **20000**), `AUDIO_SEGMENT_SECONDS`
- `REQUEST_DELAY_SECONDS` (default **15**), `CAPTION_DELAY_SECONDS` (default same; sleep **before** each caption API in a channel batch), `CHANNEL_DELAY_SECONDS` (default **15**), `MAX_RETRIES`, `CAPTION_MAX_RETRIES` (default **4** → 5 timedtext attempts), `CAPTION_BACKOFF_MIN_SECONDS` / `CAPTION_BACKOFF_MAX_SECONDS` (15s–120s), `CHANNEL_INSPECT_LIMIT`
- `MAX_VIDEO_MINUTES`
- `OPENROUTER_PRICE_IN_PER_M`, `OPENROUTER_PRICE_OUT_PER_M`
