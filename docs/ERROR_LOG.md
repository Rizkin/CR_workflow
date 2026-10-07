# Error journal

Human-readable debug/fix record for CR_workflow. **Newest entries first.**

**Who writes what**
- Scripts auto-append **open stubs** on job-level failures, and append the same events (plus LLM hard failures and failed Telegram sends of the analyst brief) to `logs/errors.log`. API keys, bot tokens, and chat ids are redacted.
- If a later **`daily_run` succeeds** (exit 0) while the latest `daily_run` stub is still **open stub**, scripts mark that stub **recovered**. That means the job ran to completion, not that the root cause is proven.
- Full RCA (symptom / impact / root cause / fix) is written when we debug in chat. Past issues from this project are backfilled below as **fixed**.

**Status values:** `open stub` · `recovered` · `fixed`

**Recovery rule:** on successful `daily_run`, update only the **latest** (topmost) entry whose **Pipeline** is `daily_run` and **Status** is `open stub`. Pipelines `yt_summarize` and `analyst_brief` are not auto-recovered.

**Entry template:** Date, Symptom, Impact, Root cause, Fix, Files touched, Status.

<!-- entries -->

## 2026-10-07 — remove Blueticks WhatsApp; Telegram-only to +61452402793

- **Date:** 2026-10-07
- **Pipeline:** daily_run
- **Symptom:** User wanted WhatsApp delivery removed and the brief sent to Telegram for phone +61452402793.
- **Impact:** Morning brief no longer goes through Blueticks / WhatsApp Web.
- **Root cause:** Product change. Prior path was `whatsapp_send.py` (Blueticks) with `BLUETICKS_TO=+61452402793`.
- **Fix:** Delete `whatsapp_send.py` and call sites. Delivery is Telegram Bot API only. Add `TELEGRAM_RECIPIENT_PHONE=+61452402793` and `--resolve-telegram-chat` to bind that account’s `TELEGRAM_CHAT_ID`. Also replace the Fed/Powell few-shot EXAMPLE in `FINAL_SYSTEM` (small-model leak).
- **Files touched:** `whatsapp_send.py` (removed), `daily_run.py`, `analyst_brief.py`, `yt_summarize.py`, `env.example`, docs, tests
- **Status:** fixed

## 2026-09-24 07:01:57 IST — daily_run exception (recovered)

- **Date:** 2026-09-24 07:01:57 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos: ERROR: [youtube:tab] @TheDuran/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getadd
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-26 08:02:16 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 574, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 236, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4640, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4516, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 4409, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4387, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 1050, in list_recent_channel_videos
    entries = _flat_channel_entries(videos_url, CHANNEL_INSPECT_LIMIT)
  File "D:\CR_workflow\yt_summarize.py", line 876, in _flat_channel_entries
    raise SummarizerError(f"yt-dlp failed to list videos for {videos_url}:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos:
ERROR: [youtube:tab] @TheDuran/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
```

## 2026-09-14 11:13:42 IST — daily_run exception (recovered)

- **Date:** 2026-09-14 11:13:42 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos: ERROR: Failed to decrypt with DPAPI. See  https://github.com/yt-dlp/yt-dlp/issues/10927  for more info ERROR: Failed to decrypt with DPAPI. See  https://github.com/yt-dlp/yt-dlp/issues/10927  for more info
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-14 11:51:53 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 522, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 203, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4315, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4191, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 4084, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4062, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 1038, in list_recent_channel_videos
    entries = _flat_channel_entries(videos_url, CHANNEL_INSPECT_LIMIT)
  File "D:\CR_workflow\yt_summarize.py", line 864, in _flat_channel_entries
    raise SummarizerError(f"yt-dlp failed to list videos for {videos_url}:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos:
ERROR: Failed to decrypt with DPAPI. See  https://github.com/yt-dlp/yt-dlp/issues/10927  for more info
ERROR: Failed to decrypt with DPAPI. See  https://github.com/yt-dlp/yt-dlp/issues/10927  for more info
```

## 2026-09-14 07:00:42 IST — daily_run: YouTube bot-check on upload dates

- **Date:** 2026-09-14 07:00:42 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to fetch upload dates:  effectively exporting YouTube cookies ERROR: [youtube] NES43_eF3sE: Sign in to confirm you�re not a bot. Use --cookies-from-browser or --cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to manually pass cookies. Also see  https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-co
- **Impact:** job exited non-zero. Content day **2026-09-13** had no digest/brief. Telegram failure ping sent.
- **Root cause:** Phase 1 listed `@TheDuran/videos` (flat playlist OK) then `_fetch_upload_meta` for the first 10 ids. YouTube bot-checked `NES43_eF3sE` and `W8mIv9BF58Y` (logged-out IP). The phrase *effectively exporting YouTube cookies* is yt-dlp's own help footer, not an export that ran. The repo had no `--cookies-from-browser` / `--cookies` wiring, so every yt-dlp call (dates, listing, subs, audio) went unauthenticated.
- **Fix:** Pass the operator's own YouTube cookies via `.env`: `YTDLP_COOKIES_FROM_BROWSER=edge` (close Edge first; Chrome often locks the DB) or `YTDLP_COOKIES_FILE` to a local gitignored cookies.txt. Wired into `_run_yt_dlp` so listing, dates, duration, subtitles, and audio all get the flags. Optional `YTDLP_SLEEP_REQUESTS`. Update yt-dlp (`python -m yt_dlp -U`) if cookies still get bot-checked. 7:00 a.m. reads `.env` automatically; no task re-register. Operator must set the var locally — cookies are never committed.
- **Files touched:** `yt_summarize.py`, `env.example`, `docs/OPERATIONS.md`, `docs/ERROR_LOG.md`, `test_ytdlp_cookies.py`, `.gitignore`, `requirements.txt`
- **Status:** fixed
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 522, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 203, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4224, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 4100, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 3993, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3971, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 950, in list_recent_channel_videos
    return _match_videos_in_window(ids, titles, days, window, cutoff, newest_first=True)
  File "D:\CR_workflow\yt_summarize.py", line 877, in _match_videos_in_window
    meta = _fetch_upload_meta(batch)
  File "D:\CR_workflow\yt_summarize.py", line 799, in _fetch_upload_meta
    raise SummarizerError(f"yt-dlp failed to fetch upload dates:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to fetch upload dates:
 effectively exporting YouTube cookies
ERROR: [youtube] NES43_eF3sE: Sign in to confirm you�re not a bot. Use --cookies-from-browser or --cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to manually pass cookies. Also see  https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies  for tips on effectively exporting YouTube cookies
ERROR: [youtube] W8mIv9BF58Y: Sign in to confirm you�re not a bot. Use --cookies-from-browser or --cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to manually pass cookies. Also see  https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies  for tips on effectively exporting YouTube cookies
```

## 2026-09-12 15:29:22 IST — daily_run exception (recovered)

- **Date:** 2026-09-12 15:29:22 IST
- **Pipeline:** daily_run
- **Symptom:** No items survived segmentation/enrichment.
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-12 17:05:27 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 522, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 238, in run_job
    markdown, meta = run_pipeline(
                     ~~~~~~~~~~~~^
        docx_path, model=ns.model, date_override=content_day.isoformat()
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\brief_core.py", line 1206, in run_pipeline
    raise BriefError("No items survived segmentation/enrichment.")
brief_core.BriefError: No items survived segmentation/enrichment.
```

## 2026-09-12 14:22:17 IST — daily_run exception (recovered)

- **Date:** 2026-09-12 14:22:17 IST
- **Pipeline:** daily_run
- **Symptom:** No items survived segmentation/enrichment.
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-13 07:29:06 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 504, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 223, in run_job
    markdown, meta = run_pipeline(
                     ~~~~~~~~~~~~^
        docx_path, model=ns.model, date_override=content_day.isoformat()
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\brief_core.py", line 1206, in run_pipeline
    raise BriefError("No items survived segmentation/enrichment.")
brief_core.BriefError: No items survived segmentation/enrichment.
```

## 2026-09-12 07:01:40 IST — daily_run exception (recovered)

- **Date:** 2026-09-12 07:01:40 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos: ERROR: [youtube:tab] @TheDuran/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getadd
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-12 12:26:31 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 504, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 200, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3506, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3386, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 3279, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3257, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 834, in list_recent_channel_videos
    entries = _flat_channel_entries(videos_url, CHANNEL_INSPECT_LIMIT)
  File "D:\CR_workflow\yt_summarize.py", line 660, in _flat_channel_entries
    raise SummarizerError(f"yt-dlp failed to list videos for {videos_url}:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos:
ERROR: [youtube:tab] @TheDuran/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
```

## 2026-09-12 00:57:09 IST — daily_run exception (recovered)

- **Date:** 2026-09-12 00:57:09 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to list videos for https://www.youtube.com/@wgowshipping/videos: ERROR: [youtube:tab] @wgowshipping/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-12 13:15:06 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 504, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 200, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3506, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3386, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 3279, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3257, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 834, in list_recent_channel_videos
    entries = _flat_channel_entries(videos_url, CHANNEL_INSPECT_LIMIT)
  File "D:\CR_workflow\yt_summarize.py", line 660, in _flat_channel_entries
    raise SummarizerError(f"yt-dlp failed to list videos for {videos_url}:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to list videos for https://www.youtube.com/@wgowshipping/videos:
ERROR: [youtube:tab] @wgowshipping/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
```

## 2026-09-12 00:47:57 IST — daily_run exception (recovered)

- **Date:** 2026-09-12 00:47:57 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos: ERROR: [youtube:tab] @TheDuran/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getadd
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-12 13:28:16 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 504, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 200, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3506, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3386, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 3279, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3257, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 834, in list_recent_channel_videos
    entries = _flat_channel_entries(videos_url, CHANNEL_INSPECT_LIMIT)
  File "D:\CR_workflow\yt_summarize.py", line 660, in _flat_channel_entries
    raise SummarizerError(f"yt-dlp failed to list videos for {videos_url}:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to list videos for https://www.youtube.com/@TheDuran/videos:
ERROR: [youtube:tab] @TheDuran/videos: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
```

## 2026-09-12 00:28:53 IST — daily_run exception (recovered)

- **Date:** 2026-09-12 00:28:53 IST
- **Pipeline:** daily_run
- **Symptom:** yt-dlp failed to fetch upload dates: ortError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)")) ERROR: [youtube] CJE3YWA4LLk: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-15 09:46:15 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 504, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 200, in run_job
    rc, newly = yts.run_channels_file(ns, auto_digest=False)
                ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3482, in run_channels_file
    jobs, _totals = collect_all_channels(args)
                    ~~~~~~~~~~~~~~~~~~~~^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3362, in collect_all_channels
    jobs, stats = collect_one_channel(
                  ~~~~~~~~~~~~~~~~~~~^
        args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\yt_summarize.py", line 3255, in collect_one_channel
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
                          ~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "D:\CR_workflow\yt_summarize.py", line 3233, in _list_source_videos
    videos = list_recent_channel_videos(source_url, args.days, window=window)
  File "D:\CR_workflow\yt_summarize.py", line 815, in list_recent_channel_videos
    return _match_videos_in_window(ids, titles, days, window, cutoff, newest_first=True)
  File "D:\CR_workflow\yt_summarize.py", line 742, in _match_videos_in_window
    meta = _fetch_upload_meta(batch)
  File "D:\CR_workflow\yt_summarize.py", line 664, in _fetch_upload_meta
    raise SummarizerError(f"yt-dlp failed to fetch upload dates:\n{err}")
yt_summarize.SummarizerError: yt-dlp failed to fetch upload dates:
ortError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
ERROR: [youtube] CJE3YWA4LLk: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
ERROR: [youtube] BW9n619JbQI: Unable to download API page: HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed) (caused by TransportError("HTTPSConnection(host='www.youtube.com', port=443): Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)"))
```

## 2026-09-11 — local LLM migration (note)

- **Date:** 2026-09-11
- **Pipeline:** daily_run
- **Symptom:** n/a (planned switch off OpenRouter as primary)
- **Impact:** Daily job now defaults to Ollama `qwen2.5:7b` for summarize / digest / brief. OpenRouter is optional fallback. Whisper uses the existing Substack faster-whisper venv first.
- **Root cause:** n/a
- **Fix:** Shared `llm_client.py`; `whisper_local.py` subprocess; `daily_run` GPU phases: captions → Whisper → unload → Ollama. Preflight fails if Ollama is down and no OpenRouter key.
- **Files touched:** `llm_client.py`, `whisper_local.py`, `yt_summarize.py`, `brief_core.py`, `daily_run.py`, `token_usage.py`, `env.example`, docs, tests
- **Status:** note

## 2026-09-05 08:10:20 IST — daily_run exception (recovered)

- **Date:** 2026-09-05 08:10:20 IST
- **Pipeline:** daily_run
- **Symptom:** No items survived segmentation/enrichment.
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-06 07:13:27 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
Traceback (most recent call last):
  File "D:\CR_workflow\daily_run.py", line 473, in main
    rc = run_job(content_day, no_telegram=args.no_telegram)
  File "D:\CR_workflow\daily_run.py", line 195, in run_job
    markdown, meta = run_pipeline(
                     ~~~~~~~~~~~~^
        docx_path, model=ns.model, date_override=content_day.isoformat()
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "D:\CR_workflow\brief_core.py", line 1111, in run_pipeline
    raise BriefError("No items survived segmentation/enrichment.")
brief_core.BriefError: No items survived segmentation/enrichment.
```

## 2026-08-29 07:19:14 IST — daily_run exception (recovered)

- **Date:** 2026-08-29 07:19:14 IST
- **Pipeline:** daily_run
- **Symptom:** daily_run failed
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-08-31 22:18:24 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
- **Traceback summary:**
```
(none)
```

## 2026-08-28 07:16:18 IST — daily_run exception (recovered)

- **Date:** 2026-08-28 07:16:18 IST
- **Pipeline:** daily_run
- **Symptom:** daily_run failed
- **Impact:** job exited non-zero
- **Root cause:** *(stub — not yet diagnosed)*
- **Fix:** *(pending)*
- **Files touched:** —
- **Status:** recovered
- **Recovery:** 2026-09-01 07:11:18 IST `daily_run` completed successfully. This marks recovery of the job, not a proven root-cause writeup.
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
