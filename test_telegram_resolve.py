"""Unit tests for Telegram recipient phone helpers (no live Bot API)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import yt_summarize as yts


class NormalizePhoneTests(unittest.TestCase):
    def test_e164(self) -> None:
        self.assertEqual(yts.normalize_telegram_phone("+61 452 402 793"), "+61452402793")
        self.assertEqual(yts.normalize_telegram_phone("61452402793"), "+61452402793")
        self.assertEqual(yts.normalize_telegram_phone(""), "")


class ListChatsTests(unittest.TestCase):
    def test_parses_private_chat(self) -> None:
        payload = {
            "ok": True,
            "result": [
                {
                    "update_id": 1,
                    "message": {
                        "chat": {
                            "id": 424242,
                            "type": "private",
                            "first_name": "Riz",
                        },
                        "from": {"username": "riz_example"},
                        "text": "hello",
                    },
                }
            ],
        }

        class _Resp:
            ok = True
            text = "{}"

            def json(self):
                return payload

        with patch.object(yts, "TELEGRAM_BOT_TOKEN", "1:token"):
            with patch.object(yts.requests, "get", return_value=_Resp()):
                chats = yts.list_telegram_chats_from_updates()
        self.assertEqual(len(chats), 1)
        self.assertEqual(chats[0]["chat_id"], "424242")
        self.assertEqual(chats[0]["username"], "riz_example")


class HintTests(unittest.TestCase):
    def test_hint_mentions_recipient_phone(self) -> None:
        with patch.object(yts, "TELEGRAM_RECIPIENT_PHONE", "+61452402793"):
            hint = yts.telegram_not_configured_hint()
        self.assertIn("+61452402793", hint)
        self.assertIn("--resolve-telegram-chat", hint)


class FinalSystemPromptTests(unittest.TestCase):
    def test_example_does_not_seed_stale_fed_names(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
