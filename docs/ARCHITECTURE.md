# Architecture

CR_workflow turns a small set of YouTube channels and playlists (plus a combined **X desk** tweet file) into one morning note. A Windows Task Scheduler job at **7:00 a.m. India Standard Time** lists uploads from the previous **1 IST calendar day**, writes per-video markdown, pulls in-window originals and quote tweets, builds a **local** daily digest, renders `summaries/cleaned-YYYY-MM-DD.pdf`, and sends **that one file** to Telegram.

The digest is an intermediate corpus (markdown + Word). It is not delivered. The cleaned deck is the note the user reads.

## 7:00 a.m. IST flow

```mermaid
flowchart TD
  A["Task Scheduler 07:00 IST<br/>CR_workflow Daily Brief"] --> B[daily_run.py]
  B --> C[Wait for network after wake]
  C --> Disk{Summary files already on disk?}
  Disk -->|yes| T["Phase 3b: tweet_pull → summaries/X desk/"]
  Disk -->|no| D["Phase 1: captions (no GPU)"]
  D --> E["List videos: previous 1 IST calendar day"]
  E --> W["Phase 2: Whisper queue then unload"]
  W --> F["Phase 3: Ollama per-video summarize"]
  F --> T
  T --> G{YouTube summaries on disk?}
  G -->|no| H["Skip digest, cleaned brief, Telegram file<br/>(already-saved videos still count; tweets alone do not)<br/>exit 0 — no failure ping"]
  G -->|yes| I["Phase 3c: Ollama digest (includes X desk)"]
  I --> J["Phase 4: unload Ollama → cleaned brief + Forge photos → PDF"]
  J --> K["summaries/cleaned-YYYY-MM-DD.pdf"]
  K --> L["One Telegram sendDocument"]
  H --> M["Upsert token_usage.csv"]
  L --> M
  B -.-> N["On exception: logs/errors.log<br/>+ ERROR_LOG.md open stub<br/>+ short Telegram failure ping"]
```

If that content day already has YouTube summary files, the job does not call yt-dlp again. A day with no summary files still lists YouTube. An X desk file alone does not send the deck. Exit **0** and a CSV row either way. **No** failure ping when the day is empty.

Job-level failure (crash, Ollama/OpenRouter hard error, Telegram send of the brief fails): exit non-zero, short Telegram text ping (no secrets), stub in `docs/ERROR_LOG.md`, line in `logs/errors.log`.

## Folder map

| Path | Role |
| --- | --- |
| `daily_run.py` | Orchestrator; GPU phases; preflight; IST window; brief Telegram; CSV flush; error stubs |
| `llm_client.py` | Ollama `/api/chat` + health; optional OpenRouter fallback |
| `whisper_local.py` | Subprocess wrapper for existing faster-whisper (WHISPER_PYTHON / WHISPER_CLI) |
| `yt_summarize.py` | Captions / Whisper / LLM summaries; channel listing; digest build (local) |
| `tweet_pull.py` | twitterapi.io last_tweets → one `summaries/X desk/YYYYMMDD_tweets.md` |
| `tweets.txt` | X handles / x.com URLs (one per line) |
| `analyst_brief.py` | CLI: digest `.docx` → analyst brief `.docx` (debug `.md` kept); optional `--telegram` |
| `brief_core.py` | Parse digest, LLM segment/enrich, deterministic markdown render |
| `token_usage.py` | IST helpers; Ollama + OpenRouter token accumulator; `token_usage.csv` upsert |
| `error_log.py` | Redaction; `logs/errors.log`; ERROR_LOG stubs / recovered |
| `channels.txt` | Channel URLs / @handles / playlist URLs (one per line) |
| `env.example` | `.env` key names (copy to `.env`; never commit secrets) |
| `summaries/` | Per-video `.md`, `X desk/YYYYMMDD_tweets.md`, `digest_YYYYMMDD.md`/`.docx`, `cleaned-YYYY-MM-DD.pdf` (docx kept beside it) |
| `logs/daily_YYYYMMDD.log` | Full job stdout (run-morning IST date) |
| `logs/errors.log` | Append-only exceptions (tokens redacted) |
| `docs/` | This file, `OPERATIONS.md`, `ERROR_LOG.md` |
| `token_usage.csv` | One row per IST **content** day |

## Main modules

### `yt_summarize.py`

Per video: captions (`youtube-transcript-api`, 429 retried) → yt-dlp `.vtt` subs → local faster-whisper (then Groq, then OpenRouter STT) → Ollama summary → `summaries/<source>/YYYYMMDD_title_VIDEOID.md`. Videos longer than 90 minutes are skipped. Re-runs skip ids that already have a file **in any source folder**. Channel batches sleep before each caption fetch (default 15s). Channel / daily runs **do not** overlap Whisper GPU and Ollama GPU.

`--channels FILE` lists each source in the listing window, summarizes new videos, and (unless `daily_run` sets `no_auto_digest`) builds the digest. Channel / orchestrated runs **do not** send per-video Telegram. Single-video CLI still can (`sendMessage`, split at 4096 chars).

#### Sources: channels and playlists

`is_playlist_target` matches only `/playlist?list=ID`; a watch URL with `&list=` stays a single video, and `channel_videos_tab_url` refuses playlists outright (stripping the query would produce the invalid `youtube.com/playlist/videos`). Playlists are listed straight from the playlist URL with the same `--flat-playlist --dump-json --playlist-end CHANNEL_INSPECT_LIMIT` call, then filtered on **upload date** exactly like a channel — a playlist contributes nothing unless its videos were published in the window. Because playlist order is not newest-first, the "stop at the first too-old video" shortcut is disabled for playlists.

The folder is the sanitized yt-dlp playlist title (falling back to the playlist id with a logged warning), plus a `.playlist.json` marker holding the id/title/url. The marker lets `--digest` map a playlist id back to its folder offline, and makes the digest label that section with the playlist name instead of each video's uploading channel. Within one run, `collect_all_channels` shares a seen-id set so a video in both a playlist and a channel is queued once; across runs, `find_summary_in_other_folders` finds it in whichever folder already owns it.

`build_and_deliver_digest` writes `digest_YYYYMMDD.md` + `.docx` only. It does **not** call Telegram. The name is historical. `collect_digest_items` also accepts `YYYYMMDD_tweets.md` (no YouTube id); SOURCE is `X desk`.

### `tweet_pull.py`

Standalone CLI and the daily-run phase after YouTube, before digest. Reads `tweets.txt`, calls `GET https://api.twitterapi.io/twitter/user/last_tweets` (`userName`, `includeReplies=false`, cursor pages), filters `createdAt` to the IST content window, keeps originals + quotes (drops replies/RTs), caps 20 per handle, summarizes the combined notes with `TWEET_SYSTEM` on `qwen3.5:2b`, writes `summaries/X desk/YYYYMMDD_tweets.md`. Sleeps ≥5s between handles. Missing `TWITTERAPI_IO_KEY` raises `TweetPullError` (job fails). Per-handle 401/429: backoff and continue. Zero kept tweets: no file. Existing day’s file: skip rewrite.

### `daily_run.py`

Scheduled and ad-hoc (`--once`, `--date`, `--dry-run`, `--register-task`). **Phase 0** preflight (Ollama tags; optional Whisper CLI; `OPENROUTER_API_KEY` required). **Phase 1** all captions. **Phase 2** Whisper then unload. **Phase 3** Ollama per-video summarize. **Phase 3b** `tweet_pull` (X desk). **Phase 3c+** digest and the cleaned deck when the content day has YouTube summary files on disk. If those files already exist, phases 1–3 do not call yt-dlp. Tweets alone do not open that path. Always lists with `no_telegram=True` for the summarizer so per-video messages stay off. After a digest exists, `cleaned_brief.run_cleaned_brief` writes `summaries/cleaned-YYYY-MM-DD.docx` from the digest text (OpenRouter only if `CLEANED_BRIEF_ENRICH=1`), converts it to `cleaned-YYYY-MM-DD.pdf` with Word, and sends **only the PDF** via Telegram `sendDocument` (can fail the job). The docx stays on disk. `--no-telegram` skips the send.

### `cleaned_brief.py`

`cleaned_brief.py summaries/digest_YYYYMMDD.docx` writes `cleaned-YYYY-MM-DD.docx` and converts it to `cleaned-YYYY-MM-DD.pdf`. Does not fetch YouTube. `--telegram` sends the PDF. Navy title bands, an accent rail, and a shaded So-what box carry the color scheme. One local Forge stock photo sits beside each item. Figures the model adds are marked in `shaded_phrases` and drawn with a gray highlight.

### `analyst_brief.py`

Own CLI: `analyst_brief.py summaries/digest_YYYYMMDD.docx`. Does not fetch YouTube. `--telegram` sends the brief on Telegram.

### `brief_core.py`

Parse is generic (H2 source sections, not a hard-coded channel list). LLM steps:

1. **Segment** — split one source section into discrete items (JSON `{"items":[{"text":...}]}`). Deterministic split wins if the model merges too aggressively.
2. **Enrich** — one item per LLM call (`max_tokens=8000`) to headline / bullets / so-what / desk tags. If JSON fails, keep claims via `fallback_item_from_text`.
3. **Render** — desks, YAML, markdown assembled in code. BLUF / watch-ahead is a third, smaller JSON pass over already-enriched items.

Desks: Geopolitics & Security, Commodities & Metals, India Macro & Domestic, Markets, Other / Cross-Cutting.

### `token_usage.py`

Ollama `prompt_eval_count` / `eval_count` (and OpenRouter `usage.prompt_tokens` / `usage.completion_tokens` on fallback) accumulated in-process, then upserted. Whisper is not logged. USD estimate is **0** for Ollama; OpenRouter fallback uses list prices (`OPENROUTER_PRICE_IN_PER_M` / `OPENROUTER_PRICE_OUT_PER_M`).

## IST lookback window

The lookback is `DEFAULT_LOOKBACK_DAYS` (**1**, defined in `token_usage.py`) IST calendar days ending with the content day. A 7:00 a.m. IST run on **26 Aug** covers videos **and tweets** published **25 Aug 00:00 ≤ t < 26 Aug 00:00 Asia/Kolkata**.

- Output filenames and the CSV `date` column use the **content** day (`2026-08-25`, `digest_20260825.*`) — the last day of the window, not its span.
- The digest accepts per-video files stamped with **any** day in the window (`ist_content_days`), which at the 1-day default is just the content day itself; a wider `--days N` pulls in the earlier days too.
- `logs/daily_YYYYMMDD.log` uses the **run-morning** IST date (`daily_20260826.log`).

Ad-hoc `yt_summarize.py --days N` without `--date` / `--ist-yesterday` still uses a UTC rolling window of N days. With `--date` / `--ist-yesterday`, `--days N` sets how many IST calendar days the window spans (`ist_content_window` / `ist_yesterday_window`).

## `token_usage.csv`

Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. One row per IST content day. A second run on the same day **adds** tokens into that row. Empty-day runs still upsert (often `0`).

## Why one Telegram file

The digest is a rollup of per-video summaries, grouped by **source**. It stays on disk. `daily_run` sends one Telegram `sendDocument`: `summaries/cleaned-YYYY-MM-DD.pdf` (caption `Cleaned brief YYYY-MM-DD`). Failure pings are short **text**, not a second document.
