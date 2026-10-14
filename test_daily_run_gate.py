"""The cleaned brief runs when the day's YouTube summaries are already on disk."""

from __future__ import annotations

import unittest

import daily_run


class YoutubeItemsOnDiskTests(unittest.TestCase):
    def test_saved_videos_count_and_tweets_do_not(self) -> None:
        items = [
            {"video_id": "abcdefghijk", "channel": "TheDuran"},
            {"video_id": "tweets", "channel": "X desk"},
        ]
        kept = daily_run.youtube_items_on_disk(items)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["video_id"], "abcdefghijk")

    def test_tweets_alone_do_not_open_the_brief(self) -> None:
        self.assertEqual(
            daily_run.youtube_items_on_disk([{"video_id": "tweets"}]),
            [],
        )


if __name__ == "__main__":
    unittest.main()
