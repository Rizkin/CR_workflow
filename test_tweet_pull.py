"""Unit tests for tweet_pull + digest ingest of YYYYMMDD_tweets.md.

HTTP is mocked. No live twitterapi.io calls.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timezone
from pathlib import Path
from unittest.mock import patch

import tweet_pull as tp
import yt_summarize as yts
from token_usage import ist_content_window

CONTENT_DAY = date(2026, 8, 25)
START, END = ist_content_window(CONTENT_DAY, 1)


def tweet(
    tid: str,
    created: str,
    text: str,
    *,
    is_reply: bool = False,
    in_reply_to: str = "",
    quoted: dict | None = None,
    retweeted: dict | None = None,
) -> dict:
    item = {
        "id": tid,
        "text": text,
        "createdAt": created,
        "isReply": is_reply,
    }
    if in_reply_to:
        item["inReplyToId"] = in_reply_to
    if quoted is not None:
        item["quoted_tweet"] = quoted
    if retweeted is not None:
        item["retweeted_tweet"] = retweeted
    return item


# 25 Aug 2026 12:00 IST = 06:30 UTC
IN_WINDOW = "Tue Aug 25 06:30:00 +0000 2026"
BEFORE_WINDOW = "Mon Aug 24 06:30:00 +0000 2026"
AFTER_WINDOW = "Wed Aug 26 06:30:00 +0000 2026"


class ParseListTests(unittest.TestCase):
    def test_parse_handles_urls_comments_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tweets.txt"
            path.write_text(
                "# comment\n"
                "\n"
                "MarioNawfal\n"
                "https://x.com/policytensor\n"
                "@zerohedge\n"
                "https://twitter.com/unusual_whales\n"
                "MarioNawfal\n"
                "https://x.com/HormuzLetter\n",
                encoding="utf-8",
            )
            handles = tp.parse_tweets_file(path)
        self.assertEqual(
            handles,
            [
                "MarioNawfal",
                "policytensor",
                "zerohedge",
                "unusual_whales",
                "HormuzLetter",
            ],
        )

    def test_seed_file_has_seven_handles(self) -> None:
        handles = tp.parse_tweets_file(tp.TWEETS_FILE)
        self.assertEqual(
            handles,
            [
                "MarioNawfal",
                "policytensor",
                "zerohedge",
                "unusual_whales",
                "HormuzLetter",
                "KobeissiLetter",
                "Macrobysunil",
            ],
        )


class WindowAndClassifyTests(unittest.TestCase):
    def test_parse_created_at_twitter_format(self) -> None:
        dt = tp.parse_created_at("Tue Dec 10 07:00:30 +0000 2024")
        self.assertIsNotNone(dt)
        assert dt is not None
        self.assertEqual(dt.astimezone(timezone.utc).year, 2024)
        self.assertEqual(dt.astimezone(timezone.utc).month, 12)
        self.assertEqual(dt.astimezone(timezone.utc).day, 10)

    def test_window_keeps_in_drops_outside(self) -> None:
        in_dt = tp.parse_created_at(IN_WINDOW)
        before = tp.parse_created_at(BEFORE_WINDOW)
        after = tp.parse_created_at(AFTER_WINDOW)
        from token_usage import in_ist_window

        self.assertEqual(in_ist_window(in_dt, START, END), "in")
        self.assertEqual(in_ist_window(before, START, END), "too_old")
        self.assertEqual(in_ist_window(after, START, END), "too_new")

    def test_drop_reply_and_retweet_keep_quote_and_original(self) -> None:
        self.assertEqual(tp.classify_tweet(tweet("1", IN_WINDOW, "hello")), "original")
        self.assertEqual(
            tp.classify_tweet(
                tweet("2", IN_WINDOW, "quoting", quoted={"text": "earlier take", "author": {"userName": "fed"}})
            ),
            "quote",
        )
        self.assertEqual(
            tp.classify_tweet(tweet("3", IN_WINDOW, "reply", is_reply=True)),
            "reply",
        )
        self.assertEqual(
            tp.classify_tweet(tweet("4", IN_WINDOW, "reply2", in_reply_to="99")),
            "reply",
        )
        self.assertEqual(
            tp.classify_tweet(tweet("5", IN_WINDOW, "RT @x: hi", retweeted={"text": "hi"})),
            "retweet",
        )
        self.assertEqual(
            tp.classify_tweet({"id": "6", "text": "RT @x: hi", "createdAt": IN_WINDOW}),
            "retweet",
        )

    def test_select_from_page_filters_and_stops_at_too_old(self) -> None:
        kept: list[dict] = []
        seen: set[str] = set()
        page = [
            tweet("new", AFTER_WINDOW, "tomorrow"),
            tweet("keep1", IN_WINDOW, "original in window"),
            tweet("reply", IN_WINDOW, "nope", is_reply=True),
            tweet("rt", IN_WINDOW, "RT @a: x", retweeted={"text": "x"}),
            tweet(
                "q1",
                IN_WINDOW,
                "my comment",
                quoted={"text": "quoted body", "author": {"userName": "src"}},
            ),
            tweet("old", BEFORE_WINDOW, "yesterday original"),
        ]
        hit_cap, hit_too_old = tp.select_from_page(
            page, handle="zerohedge", start=START, end=END, seen_ids=seen, kept=kept
        )
        self.assertFalse(hit_cap)
        self.assertTrue(hit_too_old)
        self.assertEqual([it["id"] for it in kept], ["keep1", "q1"])
        self.assertEqual(kept[1]["kind"], "quote")
        self.assertIn("Quoted @src: quoted body", kept[1]["text"])
        self.assertNotIn("likeCount", kept[0])

    def test_notes_blob_has_no_engagement(self) -> None:
        notes = tp.format_notes_blob(
            [
                {
                    "handle": "zerohedge",
                    "kind": "original",
                    "text": "CPI printed 3.1%",
                    "id": "1",
                }
            ]
        )
        self.assertIn("@zerohedge", notes)
        self.assertIn("CPI printed 3.1%", notes)
        self.assertNotIn("like", notes.lower())
        self.assertNotIn("view", notes.lower())


class CapAndEnvelopeTests(unittest.TestCase):
    def test_twenty_cap_and_data_tweets_envelope(self) -> None:
        pages = []
        first = [
            tweet(f"a{i}", IN_WINDOW, f"post {i}")
            for i in range(15)
        ]
        second = [
            tweet(f"b{i}", IN_WINDOW, f"more {i}")
            for i in range(10)
        ]
        pages.append({"data": {"tweets": first, "has_next_page": True, "next_cursor": "c2"}})
        pages.append({"tweets": second, "has_next_page": False, "next_cursor": ""})
        calls = {"n": 0}

        def fetch(handle: str, cursor: str | None = None) -> dict:
            idx = calls["n"]
            calls["n"] += 1
            return pages[idx]

        kept = tp.collect_handle_tweets(
            "zerohedge",
            START,
            END,
            cap=20,
            page_delay=0,
            fetch_page=fetch,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(len(kept), 20)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(kept[0]["id"], "a0")
        self.assertEqual(kept[19]["id"], "b4")

    def test_stop_when_page_falls_before_window(self) -> None:
        def fetch(handle: str, cursor: str | None = None) -> dict:
            if cursor:
                raise AssertionError("should not page after too-old")
            return {
                "tweets": [
                    tweet("old1", BEFORE_WINDOW, "yesterday"),
                    tweet("old2", BEFORE_WINDOW, "also yesterday"),
                ],
                "has_next_page": True,
                "next_cursor": "nope",
            }

        kept = tp.collect_handle_tweets(
            "zerohedge",
            START,
            END,
            page_delay=0,
            fetch_page=fetch,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(kept, [])

    def test_dedupe_by_id_across_handles(self) -> None:
        def fetch(handle: str, cursor: str | None = None) -> dict:
            return {"tweets": [tweet("same", IN_WINDOW, f"from {handle}")]}

        items = tp.collect_all_handles(
            ["a", "b"],
            START,
            END,
            handle_delay=0,
            page_delay=0,
            fetch_page=fetch,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(len(items), 1)

    def test_401_continues_other_handles(self) -> None:
        def fetch(handle: str, cursor: str | None = None) -> dict:
            if handle == "bad":
                raise tp.HandleHttpError("bad", 401)
            return {"tweets": [tweet("ok1", IN_WINDOW, "kept")]}

        items = tp.collect_all_handles(
            ["bad", "good"],
            START,
            END,
            handle_delay=0,
            page_delay=0,
            fetch_page=fetch,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual([it["handle"] for it in items], ["good"])


class RunSkipAndKeyTests(unittest.TestCase):
    def test_empty_skip_does_not_write_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            list_path = root / "tweets.txt"
            list_path.write_text("zerohedge\n", encoding="utf-8")
            env = patch.dict(os.environ, {"TWITTERAPI_IO_KEY": "unit-test-key"}, clear=False)
            env.start()
            self.addCleanup(env.stop)

            def fetch(handle: str, cursor: str | None = None) -> dict:
                return {"tweets": [tweet("old", BEFORE_WINDOW, "too old")]}

            out = tp.run_for_content_day(
                CONTENT_DAY,
                save_dir=root,
                tweets_file=list_path,
                handle_delay=0,
                page_delay=0,
                fetch_page=fetch,
                sleep_fn=lambda _s: None,
                summarize_fn=lambda notes, model: "should not run",
                postprocess=False,
            )
            self.assertIsNone(out)
            self.assertFalse(tp.tweets_output_path(root, CONTENT_DAY).exists())

    def test_missing_key_fails(self) -> None:
        env = patch.dict(os.environ, {"TWITTERAPI_IO_KEY": ""}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(tp.TweetPullError) as ctx:
                tp.run_for_content_day(
                    CONTENT_DAY,
                    save_dir=Path(tmp),
                    sleep_fn=lambda _s: None,
                    summarize_fn=lambda notes, model: "nope",
                    postprocess=False,
                )
        self.assertIn("TWITTERAPI_IO_KEY", str(ctx.exception))

    def test_cli_missing_key_is_nonzero(self) -> None:
        env = patch.dict(os.environ, {"TWITTERAPI_IO_KEY": ""}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        with tempfile.TemporaryDirectory() as tmp:
            rc = tp.main(["--date", CONTENT_DAY.isoformat(), "--save-dir", tmp])
        self.assertEqual(rc, 1)

    def test_existing_file_is_not_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = tp.tweets_output_path(root, CONTENT_DAY)
            dest.parent.mkdir(parents=True)
            dest.write_text("already here\n", encoding="utf-8")
            env = patch.dict(os.environ, {"TWITTERAPI_IO_KEY": "unit-test-key"}, clear=False)
            env.start()
            self.addCleanup(env.stop)
            called = {"n": 0}

            def fetch(handle: str, cursor: str | None = None) -> dict:
                called["n"] += 1
                return {"tweets": []}

            out = tp.run_for_content_day(
                CONTENT_DAY,
                save_dir=root,
                tweets_file=root / "missing.txt",
                fetch_page=fetch,
                sleep_fn=lambda _s: None,
                postprocess=False,
            )
            self.assertEqual(out, dest)
            self.assertEqual(called["n"], 0)
            self.assertEqual(dest.read_text(encoding="utf-8"), "already here\n")

    def test_writes_combined_file_via_tweed_system_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            list_path = root / "tweets.txt"
            list_path.write_text("zerohedge\n", encoding="utf-8")
            env = patch.dict(os.environ, {"TWITTERAPI_IO_KEY": "unit-test-key"}, clear=False)
            env.start()
            self.addCleanup(env.stop)

            def fetch(handle: str, cursor: str | None = None) -> dict:
                return {"tweets": [tweet("1", IN_WINDOW, "CPI printed 3.1%")]}

            def summarize(notes: str, model: str) -> str:
                self.assertIn("CPI printed 3.1%", notes)
                self.assertEqual(model, "qwen3.5:2b")
                return (
                    "TL;DR: @zerohedge cites a 3.1% CPI print.\n"
                    "Key points:\n"
                    "- @zerohedge says CPI printed 3.1%.\n"
                    "Tags: inflation, cpi\n"
                    "Entities: CPI\n"
                )

            out = tp.run_for_content_day(
                CONTENT_DAY,
                save_dir=root,
                tweets_file=list_path,
                model="qwen3.5:2b",
                handle_delay=0,
                page_delay=0,
                fetch_page=fetch,
                sleep_fn=lambda _s: None,
                summarize_fn=summarize,
                postprocess=False,
            )
            self.assertIsNotNone(out)
            assert out is not None
            self.assertEqual(out.name, "20260825_tweets.md")
            self.assertEqual(out.parent.name, "X desk")
            text = out.read_text(encoding="utf-8")
            self.assertIn("TL;DR:", text)
            self.assertIn("Key points:", text)
            self.assertIn("Tags:", text)
            self.assertIn("Entities:", text)

    def test_write_calls_postprocess_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            list_path = root / "tweets.txt"
            list_path.write_text("zerohedge\n", encoding="utf-8")
            env = patch.dict(os.environ, {"TWITTERAPI_IO_KEY": "unit-test-key"}, clear=False)
            env.start()
            self.addCleanup(env.stop)

            def fetch(handle: str, cursor: str | None = None) -> dict:
                return {"tweets": [tweet("1", IN_WINDOW, "CPI printed 3.1%")]}

            with patch.object(tp, "maybe_postprocess_tweets") as pp:
                out = tp.run_for_content_day(
                    CONTENT_DAY,
                    save_dir=root,
                    tweets_file=list_path,
                    model="qwen3.5:2b",
                    handle_delay=0,
                    page_delay=0,
                    fetch_page=fetch,
                    sleep_fn=lambda _s: None,
                    summarize_fn=lambda notes, model: "TL;DR: x\nKey points:\n- @z says hi.\n",
                    postprocess=True,
                )
            self.assertIsNotNone(out)
            pp.assert_called_once()
            self.assertEqual(pp.call_args.kwargs.get("force"), True)


class DigestAcceptsTweetsTests(unittest.TestCase):
    def test_digest_accepts_tweets_md_without_youtube_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "X desk"
            folder.mkdir()
            (folder / "20260825_tweets.md").write_text(
                "(summary via twitterapi.io)\n\n"
                "TL;DR: Desks flag a 3.1% CPI print.\n\n"
                "Key points:\n"
                "- @zerohedge says CPI printed 3.1%.\n"
                "Tags: inflation\n"
                "Entities: CPI\n",
                encoding="utf-8",
            )
            (root / "TheDuran").mkdir()
            items = yts.collect_digest_items(
                root,
                1,
                ["https://www.youtube.com/@TheDuran"],
                content_day=CONTENT_DAY,
                lookback_days=1,
            )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["channel"], "X desk")
        self.assertEqual(items[0]["title"], "X desk")
        self.assertEqual(items[0]["video_id"], "tweets")
        notes = yts.format_digest_notes(items)
        self.assertIn("SOURCE: X desk", notes)
        self.assertIn("CPI printed 3.1%", notes)
        self.assertIn("TL;DR:", notes)


class PromptTests(unittest.TestCase):
    def test_tweet_system_is_not_final_system(self) -> None:
        self.assertNotEqual(tp.TWEET_SYSTEM, yts.FINAL_SYSTEM)
        self.assertIn("TL;DR:", tp.TWEET_SYSTEM)
        self.assertIn("Key points:", tp.TWEET_SYSTEM)
        self.assertIn("Tags:", tp.TWEET_SYSTEM)
        self.assertIn("Entities:", tp.TWEET_SYSTEM)
        self.assertIn("@handle", tp.TWEET_SYSTEM)
        for banned in ("Jerome Powell", "Federal Reserve", "@federalreserve", "CPI printed 3.1"):
            self.assertNotIn(banned, tp.TWEET_SYSTEM)

    def test_summarize_drops_names_absent_from_notes(self) -> None:
        notes = "@TankerDesk says 18 laden VLCCs are waiting at Bab el-Mandeb."
        leaked = (
            "TL;DR: The Fed will stay on hold.\n"
            "Key points:\n"
            "- @TankerDesk says 18 laden VLCCs are waiting at Bab el-Mandeb.\n"
            "- Jerome Powell said the Federal Reserve will cut.\n"
            "Tags: shipping\n"
            "Entities: Bab el-Mandeb, Jerome Powell, Federal Reserve\n"
        )
        with patch.object(tp, "llm_chat", return_value=leaked):
            out = tp.summarize_tweets(notes, "qwen3.5:2b")
        self.assertNotIn("Powell", out)
        self.assertNotIn("Federal Reserve", out)
        self.assertIn("Bab el-Mandeb", out)
        self.assertIn("18", out)


if __name__ == "__main__":
    unittest.main()
