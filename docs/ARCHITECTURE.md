# Architecture

CR_workflow turns a small set of YouTube channels into one morning analyst note. A Windows Task Scheduler job at **7:00 a.m. India Standard Time** lists yesterday’s uploads, writes per-video markdown, builds a **local** daily digest, renders an Obsidian analyst brief, and sends **that one brief file** to Telegram.

The digest is an intermediate corpus (markdown + Word). It is not delivered. The brief is the desk-regrouped note the user actually reads.

## 7:00 a.m. IST flow

```mermaid
flowchart TD
  A["Task Scheduler 07:00 IST<br/>CR_workflow Daily Brief"] --> B[daily_run.py]
  B --> C[Wait for network after wake]
  C --> D["channels.txt → yt_summarize.py"]
  D --> E["List videos: previous IST calendar day"]
  E --> F{Any new videos?}
  F -->|no| G["Skip digest, brief, Telegram file<br/>exit 0 — no failure ping"]
  F -->|yes| H["Per-video .md under summaries/Channel/"]
  H --> I["Digest .md + .docx — local only"]
  I --> J["brief_core: segment → enrich → render"]
  J --> K["summaries/analyst-brief-YYYY-MM-DD.md"]
  K --> L["One Telegram sendDocument"]
  G --> M["Upsert token_usage.csv"]
  L --> M
  B -.-> N["On exception: logs/errors.log<br/>+ ERROR_LOG.md open stub<br/>+ short Telegram failure ping"]
```

Empty day (zero new videos) is success: exit **0**, CSV row still written (often zeros), **no** failure ping.

Job-level failure (crash, OpenRouter hard error, Telegram send of the brief fails): exit non-zero, short Telegram text ping (no secrets), stub in `docs/ERROR_LOG.md`, line in `logs/errors.log`.

## Folder map

| Path | Role |
| --- | --- |
| `daily_run.py` | Orchestrator; Task Scheduler entry; IST window; brief Telegram; CSV flush; error stubs |
| `yt_summarize.py` | Captions / Whisper / OpenRouter summaries; channel listing; digest build (local) |
| `analyst_brief.py` | CLI: digest `.docx` → analyst brief `.md`; optional `--telegram` |
| `brief_core.py` | Parse digest, LLM segment/enrich, deterministic markdown render |
| `token_usage.py` | IST helpers; OpenRouter token accumulator; `token_usage.csv` upsert |
| `error_log.py` | Redaction; `logs/errors.log`; ERROR_LOG stubs / recovered |
| `channels.txt` | Channel URLs / @handles (one per line) |
| `env.example` | `.env` key names (copy to `.env`; never commit secrets) |
| `summaries/` | Per-video `.md`, `digest_YYYYMMDD.md`/`.docx`, `analyst-brief-YYYY-MM-DD.md` |
| `logs/daily_YYYYMMDD.log` | Full job stdout (run-morning IST date) |
| `logs/errors.log` | Append-only exceptions (tokens redacted) |
| `docs/` | This file, `OPERATIONS.md`, `ERROR_LOG.md` |
| `token_usage.csv` | One row per IST **content** day |

## Main modules

### `yt_summarize.py`

Per video: captions (`youtube-transcript-api`, 429 retried) → yt-dlp `.vtt` subs → optional Groq Whisper → OpenRouter summary → `summaries/<channel>/YYYYMMDD_title_VIDEOID.md`. Videos longer than 90 minutes are skipped. Re-runs skip ids that already have a file. Channel batches sleep before each caption fetch (default 15s).

`--channels FILE` lists each channel in the listing window, summarizes new videos, and (unless `daily_run` sets `no_auto_digest`) builds the digest. Channel / orchestrated runs **do not** send per-video Telegram. Single-video CLI still can (`sendMessage`, split at 4096 chars).

`build_and_deliver_digest` writes `digest_YYYYMMDD.md` + `.docx` only. It does **not** call Telegram. The name is historical.

### `daily_run.py`

Scheduled and ad-hoc (`--once`, `--date`, `--dry-run`, `--register-task`). Always lists with `no_telegram=True` for the summarizer so per-video messages stay off. After a digest exists, runs `brief_core.run_pipeline` and `sendDocument`s **only** the brief.

### `analyst_brief.py`

Own CLI: `analyst_brief.py summaries/digest_YYYYMMDD.docx`. Does not fetch YouTube. `--telegram` sends the brief only.

### `brief_core.py`

Parse is generic (H2 source sections, not a hard-coded channel list). LLM steps:

1. **Segment** — split one source section into discrete items (JSON `{"items":[{"text":...}]}`). Deterministic split wins if the model merges too aggressively.
2. **Enrich** — one item per OpenRouter call (`max_tokens=8000`) to headline / bullets / so-what / desk tags. If JSON fails, keep claims via `fallback_item_from_text`.
3. **Render** — desks, YAML, markdown assembled in code. BLUF / watch-ahead is a third, smaller JSON pass over already-enriched items.

Desks: Geopolitics & Security, Commodities & Metals, India Macro & Domestic, Markets, Other / Cross-Cutting.

### `token_usage.py`

OpenRouter `usage.prompt_tokens` / `usage.completion_tokens` accumulated in-process, then upserted. Groq is not logged. USD estimate uses list prices for `OPENROUTER_MODEL` (Haiku 4.5 default: $1/M in, $5/M out; override with `OPENROUTER_PRICE_IN_PER_M` / `OPENROUTER_PRICE_OUT_PER_M`).

## IST yesterday window

A 7:00 a.m. IST run on **26 Aug** covers videos published **25 Aug 00:00 ≤ t < 26 Aug 00:00 Asia/Kolkata**.

- Output filenames and the CSV `date` column use the **content** day (`2026-08-25`, `digest_20260825.*`).
- `logs/daily_YYYYMMDD.log` uses the **run-morning** IST date (`daily_20260826.log`).

Ad-hoc `yt_summarize.py --days N` without `--date` / `--ist-yesterday` still uses a UTC rolling window. The daily job always uses the IST calendar day (`--date` / `ist_yesterday_window`).

## `token_usage.csv`

Columns: `date,prompt_tokens,completion_tokens,total_tokens,usd_est,model`. One row per IST content day. A second run on the same day **adds** tokens into that row. Empty-day runs still upsert (often `0`).

## Why brief-only Telegram

The digest is a faithful rollup of per-video TL;DRs, grouped by **source**. The brief regroups by **desk**, ranks a BLUF, and is the single file meant to be read on the phone. Sending both duplicated the day and mixed an intermediate artifact with the product. `daily_run` therefore sends one `sendDocument` (caption `Analyst brief YYYY-MM-DD`). Failure pings are short **text**, not a second document.
