"""Mocked tests for 4k-word map-reduce summarization (no live Ollama)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import yt_summarize as yts


def _words(n: int, *, punct_every: int | None = None) -> str:
    parts = []
    for i in range(1, n + 1):
        if punct_every and i % punct_every == 0:
            parts.append(f"w{i}.")
        else:
            parts.append(f"w{i}")
    return " ".join(parts)


class SplitTranscriptChunksTests(unittest.TestCase):
    def test_snaps_to_nearest_sentence_end_when_punctuation_exists(self) -> None:
        # 10 words, limit 6: target is after w6; nearest ". ? !" is w5.
        text = "One two three four five. six seven eight nine ten"
        chunks = yts.split_transcript_chunks(text, 6)
        self.assertEqual(chunks, ["One two three four five.", "six seven eight nine ten"])
        self.assertEqual(sum(len(c.split()) for c in chunks), 10)

    def test_hard_word_cut_when_no_sentence_punctuation(self) -> None:
        text = "one two three four five six seven eight"
        chunks = yts.split_transcript_chunks(text, 5)
        self.assertEqual(chunks, ["one two three four five", "six seven eight"])

    def test_empty_and_short_are_single_or_empty(self) -> None:
        self.assertEqual(yts.split_transcript_chunks("", 4), [])
        self.assertEqual(yts.split_transcript_chunks("  \n  ", 4), [])
        self.assertEqual(yts.split_transcript_chunks("only four words here", 4), ["only four words here"])

    def test_small_limit_keeps_zero_overlap(self) -> None:
        text = _words(25, punct_every=5)
        chunks = yts.split_transcript_chunks(text, 8)
        joined = " ".join(chunks).split()
        self.assertEqual(joined, text.split())
        self.assertGreaterEqual(len(chunks), 2)

    def test_overlap_repeats_trailing_words(self) -> None:
        text = _words(20, punct_every=5)
        chunks = yts.split_transcript_chunks(text, 8, overlap=3, min_tail_ratio=0.0)
        self.assertGreaterEqual(len(chunks), 2)
        first = chunks[0].split()
        second = chunks[1].split()
        self.assertEqual(second[:3], first[-3:])

    def test_tail_merge_below_ratio(self) -> None:
        # 12 words, limit 10, last unit is 2 words (< 0.40 * 10).
        text = "a b c d e f g h i j. k l"
        chunks = yts.split_transcript_chunks(text, 10, overlap=0, min_tail_ratio=0.40)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0].split()), 12)


class SummarizeMapReduceTests(unittest.TestCase):
    def setUp(self) -> None:
        log_p = patch.object(yts, "log", lambda _msg: None)
        log_p.start()
        self.addCleanup(log_p.stop)

    def test_short_transcript_is_one_final_system_call(self) -> None:
        transcript = _words(20)
        with patch.object(yts, "effective_max_words_single_pass", return_value=4000):
            with patch.object(yts, "chat", return_value="TL;DR: short") as chat:
                out = yts.summarize(transcript, "Title", "Author", "qwen3.5:2b")
        self.assertEqual(out, "TL;DR: short")
        self.assertEqual(chat.call_count, 1)
        system, user, model = chat.call_args[0][:3]
        self.assertEqual(system, yts.FINAL_SYSTEM)
        self.assertIn("Transcript:", user)
        self.assertIn("Title", user)
        self.assertIn("Write exactly", user)
        self.assertEqual(model, "qwen3.5:2b")
        self.assertEqual(chat.call_args.kwargs.get("max_tokens"), yts.SUMMARY_MAX_TOKENS)

    def test_long_transcript_is_n_chunk_calls_then_one_reduce(self) -> None:
        transcript = _words(9000)
        expected_chunks = len(yts.split_transcript_chunks(transcript, yts.CHUNK_TARGET_WORDS))
        replies = [f"- chunk-{i}" for i in range(1, expected_chunks + 1)] + ["TL;DR: merged"]

        def _chat(system: str, user: str, model: str, **kwargs: object) -> str:
            return replies.pop(0)

        with patch.object(yts, "effective_max_words_single_pass", return_value=4000):
            with patch.object(yts, "chat", side_effect=_chat) as chat:
                out = yts.summarize(transcript, "Long", "Chan", "qwen3.5:2b")
        self.assertEqual(out, "TL;DR: merged")
        self.assertGreaterEqual(expected_chunks, 2)
        self.assertEqual(chat.call_count, expected_chunks + 1)
        for call in chat.call_args_list[:-1]:
            self.assertEqual(call[0][0], yts.CHUNK_SYSTEM)
            self.assertIn("Transcript part:", call[0][1])
            self.assertIn("Write between 3 and 8 bullets", call[0][1])
        reduce_call = chat.call_args_list[-1]
        self.assertEqual(reduce_call[0][0], yts.FINAL_SYSTEM)
        reduce_user = reduce_call[0][1]
        self.assertTrue(reduce_user.startswith("Video title: Long"))
        self.assertIn("Write exactly", reduce_user)
        self.assertIn(yts.REDUCE_USER_PREFIX.strip(), reduce_user)
        self.assertIn(f"--- Chunk 1 of {expected_chunks} ---", reduce_user)
        self.assertIn("- chunk-1", reduce_user)
        self.assertEqual(reduce_call.kwargs.get("max_tokens"), yts.SUMMARY_MAX_TOKENS)

    def test_chunk_prompt_does_not_ask_for_tags(self) -> None:
        self.assertNotIn("Tags:", yts.CHUNK_SYSTEM)
        self.assertNotIn("Entities:", yts.CHUNK_SYSTEM)
        self.assertNotIn("TL;DR", yts.CHUNK_SYSTEM)
        transcript = _words(5000)
        with patch.object(yts, "effective_max_words_single_pass", return_value=4000):
            with patch.object(yts, "chat", return_value="- point") as chat:
                yts.summarize(transcript, "T", "A", "m")
        for call in chat.call_args_list[:-1]:
            self.assertNotIn("Tags", call[0][0])
            self.assertEqual(call[0][0], yts.CHUNK_SYSTEM)


class FinalSystemPromptTests(unittest.TestCase):
    def test_example_does_not_seed_stale_fed_names(self) -> None:
        # qwen3.5:2b copies few-shot people/claims into unrelated videos.
        prompt = yts.FINAL_SYSTEM
        for banned in (
            "Jerome Powell",
            "Federal Reserve",
            "2024 BIS",
            "services inflation",
            "term premium",
        ):
            self.assertNotIn(banned, prompt)
        self.assertIn("format only", prompt.lower())


class BulletTargetTests(unittest.TestCase):
    def test_scales_with_spoken_minutes(self) -> None:
        self.assertEqual(yts.bullet_target(130 * 5), 4)
        self.assertEqual(yts.bullet_target(130 * 12), 6)
        self.assertEqual(yts.bullet_target(130 * 30), 8)
        self.assertEqual(yts.bullet_target(130 * 60), yts.MAX_KEY_POINTS_SINGLE)
        self.assertEqual(yts.bullet_target(130 * 90, reduce=True), yts.MAX_KEY_POINTS_LONG)


if __name__ == "__main__":
    unittest.main()
