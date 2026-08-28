# Error journal

Human-readable debug/fix record for CR_workflow. **Newest entries first.**

**Who writes what**
- Scripts auto-append **open stubs** on job-level failures, and append the same events (plus OpenRouter hard failures and failed Telegram sends of the analyst brief) to `logs/errors.log`. API keys, bot tokens, and chat ids are redacted.
- If a later **`daily_run` succeeds** (exit 0) while the latest `daily_run` stub is still **open stub**, scripts mark that stub **recovered**. That means the job ran to completion, not that the root cause is proven.
- Full RCA (symptom / impact / root cause / fix) is written when we debug in chat. Past issues from this project are backfilled below as **fixed**.

**Status values:** `open stub` · `recovered` · `fixed`

**Recovery rule:** on successful `daily_run`, update only the **latest** (topmost) entry whose **Pipeline** is `daily_run` and **Status** is `open stub`. Pipelines `yt_summarize` and `analyst_brief` are not auto-recovered.

**Entry template:** Date, Symptom, Impact, Root cause, Fix, Files touched, Status.

<!-- entries -->

## 2026-08-28 07:16:18 IST — daily_run exception (open stub)

- **Date:** 2026-08-28 07:16:18 IST
- **Pipeline:** daily_run
- **Symptom:** daily_run failed
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** open stub
- **Traceback summary:**
```
(none)
```

## 2026-08-27 18:03:26 IST — yt_summarize exception (open stub)

- **Date:** 2026-08-27 18:03:26 IST
- **Pipeline:** yt_summarize (manual CLI test during debug)
- **Symptom:** OpenRouter STT returned empty text for a 1-minute Hindi-only clip (`_NyUexQIF6g`) when `language=en` was forced.
- **Impact:** None — smoke-test only, not a scheduled run. Fixed by removing the `language` param so Whisper auto-detects.
- **Status:** fixed

## 2026-08-27 07:03:40 IST — daily_run: caption timedtext 429 treated as “no captions”

- **Date:** 2026-08-27 07:03:40 IST
- **Pipeline:** daily_run
- **Symptom:** 7:00 a.m. IST job (content day **2026-08-26**) listed 14 videos then failed every one with “no captions and GROQ_API_KEY isn't set”. Exit 1, no digest, no analyst brief, Telegram failure ping. Task last result 1.
- **Impact:** Missed morning brief for IST 26 Aug. `token_usage.csv` row for 2026-08-26 stayed at 0 tokens.
- **Root cause:** Captions **were** available (`list()` returned `en` / `hi` tracks). YouTube **timedtext** returned HTTP 429 (`IpBlocked`). `get_captions()` caught the base `CouldNotRetrieveTranscript` and returned `None`, so the job logged “No captions found” and fell through to Groq Whisper. `GROQ_API_KEY` is blank (optional by design). All 14 videos failed; `newly_summarized=0` skipped digest/brief. Not a scheduler/timezone miss: window was IST 2026-08-26, last run 27 Aug 07:00:02.
- **Fix (mitigated):** Do **not** map 429 / `IpBlocked` to “no captions.” Classify rate-limit vs missing tracks. Retry timedtext **5 attempts** (4 retries) with exponential backoff + jitter (**15s–2 min**), honoring `Retry-After` when present. Channel batches sleep **before** each caption fetch (`CAPTION_DELAY_SECONDS` / `REQUEST_DELAY_SECONDS`, default **15s**; listing 14 videos then hammering timedtext is what tripped the block). Then **yt-dlp** `--write-auto-subs` / `--write-subs` `--skip-download`. If that also 429s: **Groq Whisper** only when `GROQ_API_KEY` is set; otherwise fail **that video** with “YouTube rate-limited captions” (continue the batch). Logs say rate-limited vs no-transcript vs whisper. Do **not** immediately rerun a full 14-video scrape after a 429 — wait. No proxies / IP rotation.
- **Files touched:** `yt_summarize.py`, `daily_run.py`, `env.example`, `test_captions.py`, `docs/ERROR_LOG.md`, `docs/OPERATIONS.md`, `README.md`, `docs/ARCHITECTURE.md`
- **Status:** fixed

## 2026-08-26 — Analyst brief dropped ThePrint / source facts

- **Date:** 2026-08-26
- **Pipeline:** analyst_brief
- **Symptom:** The analyst brief was much thinner than the daily digest. ThePrint coverage and numbered facts from large source sections were missing; The Duran items that survived looked compressed.
- **Impact:** Morning note was not usable as a desk-regrouped read of the digest. Telegram delivered a brief that omitted most of one channel’s day.
- **Root cause:** Enrichment asked OpenRouter for **one JSON payload for an entire huge section** (ThePrint as a single blob). The model output truncated or misaligned, so the parser dropped that section. Remaining items were then squeezed by tight render caps (~12-word headlines, ~20-word bullets, max 3 bullets; low-conviction items collapsed to a single bullet with no “So what”).
- **Fix:** Enrich **one digest item at a time** (`max_tokens=8000`), keep source-text fallback when JSON fails, and raise render caps so facts are not stripped (headlines 40 words, bullets 80 words / up to 16, implication 160 words). Prompting now says not to drop claims to meet a length target.
- **Files touched:** `brief_core.py` (`enrich_items` / `_enrich_one`, `HEADLINE_MAX_WORDS` / `BULLET_MAX_WORDS` / `IMPLICATION_MAX_WORDS` / `MAX_BULLETS`, `fallback_item_from_text`, `ENRICH_SYSTEM`)
- **Status:** fixed

## 2026-08-26 — Telegram sent two files (digest + analyst brief)

- **Date:** 2026-08-26
- **Pipeline:** daily_run
- **Symptom:** The 7:00 a.m. job (and orchestrated runs) delivered **two** Telegram documents: the daily digest `.docx` and the analyst brief `.md`. The user wanted **only the analyst brief**.
- **Impact:** Inbox noise; the digest is an intermediate corpus, not the morning file.
- **Root cause:** `daily_run.py` sent the analyst brief via `sendDocument` **and** still sent the digest Word file after it was written (extra `sendDocument`). Product intent by then was brief-only.
- **Fix:** Remove the digest Telegram send from `daily_run.py`. Keep a single `send_or_fail` of `analyst-brief-YYYY-MM-DD.md`. Digest `.md` / `.docx` stay local.
- **Files touched:** `daily_run.py` (`run_job` / `send_or_fail`)
- **Status:** fixed

## 2026-08-26 — Digest `build_and_deliver_digest` still Telegram-sent the Word file

- **Date:** 2026-08-26 (behavior dated from the original digest feature; closed the same day as the two-file bug)
- **Pipeline:** yt_summarize
- **Symptom:** `build_and_deliver_digest` posted `digest_YYYYMMDD.docx` via Telegram `sendDocument` on `--channels` auto-digest (and the same helper is what `daily_run` calls to write the digest). That path would keep sending the Word file even after the orchestrator was supposed to be brief-only.
- **Impact:** Ad-hoc `--channels` runs and the daily job could both deliver the digest; combined with the brief send, users got two files.
- **Root cause:** Digest delivery was originally designed as “Telegram the `.docx`.” The function name still says deliver; it kept the send after the product changed to brief-only.
- **Fix:** `build_and_deliver_digest` (and `--digest-docx` rebuild) write local files only and log that Telegram delivery is the analyst brief. `daily_run` is the one sendDocument of the brief.
- **Files touched:** `yt_summarize.py` (`build_and_deliver_digest`, `rebuild_digest_docx_from_md`)
- **Status:** fixed

## 2026-08-25 — Windows console `UnicodeEncodeError` on summary emoji

- **Date:** 2026-08-25
- **Pipeline:** yt_summarize
- **Symptom:** Printing a per-video summary crashed with `UnicodeEncodeError` on Windows consoles (typically `cp1252`) when the header included emoji such as 🎬.
- **Impact:** A successful summarize could still exit non-zero at print time; `--no-telegram` / local preview was unusable on a default Windows terminal.
- **Root cause:** `print()` used the console encoding. Summaries prefix a 🎬 title line; cp1252 cannot encode that character.
- **Fix:** Reconfigure stdout/stderr with `errors="replace"` and print through `safe_print` (encode/decode replace fallback). `daily_run`’s tee to `logs/daily_*.log` forwards `reconfigure` so the console side does not throw.
- **Files touched:** `yt_summarize.py` (`_configure_stdio`, `safe_print`), `brief_core.py` (same helpers), `daily_run.py` (`_Tee.reconfigure`)
- **Status:** fixed
