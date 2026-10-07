"""Unit tests for secret redaction, ERROR_LOG stubs, and recovered markers."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import error_log
from token_usage import IST


class RedactTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(
            os.environ,
            {
                "OPENROUTER_API_KEY": "sk-or-v1-unittest-openrouter-key",
                "GROQ_API_KEY": "gsk_unittest_groq_key",
                "TELEGRAM_BOT_TOKEN": "123456789:AAHunittestBotTokenValueXX",
                "TELEGRAM_CHAT_ID": "-1001234567890",
                "TWITTERAPI_IO_KEY": "new1_unittest_twitterapi_io_key",
                "BLUETICKS_API_KEY": "bt_live_unittest_blueticks_key_xx",
                "BLUETICKS_TO": "+919800000000",
                "BLUETICKS_TO_OVERRIDE": "+61452402793",
                "BLUETICKS_TO_OVERRIDE_DATE": "2026-09-15",
                "WHATSAPP_TOKEN": "EAAG_unittest_whatsapp_token_value_xx",
                "WHATSAPP_TO": "919800000000",
                "WHATSAPP_PHONE_NUMBER_ID": "123456789012345",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_redacts_env_secrets_and_common_shapes(self) -> None:
        raw = (
            "OPENROUTER_API_KEY=sk-or-v1-unittest-openrouter-key "
            "Bearer sk-or-v1-unittest-openrouter-key "
            "https://api.telegram.org/bot123456789:AAHunittestBotTokenValueXX/sendDocument "
            "chat_id=-1001234567890 "
            "TELEGRAM_CHAT_ID=-1001234567890 "
            "gsk_unittest_groq_key "
            "TWITTERAPI_IO_KEY=new1_unittest_twitterapi_io_key "
            "BLUETICKS_API_KEY=bt_live_unittest_blueticks_key_xx "
            "Bearer bt_live_unittest_blueticks_key_xx "
            "BLUETICKS_TO=+919800000000 "
            "BLUETICKS_TO_OVERRIDE=+61452402793 "
            "BLUETICKS_TO_OVERRIDE_DATE=2026-09-15 "
            "WHATSAPP_TOKEN=EAAG_unittest_whatsapp_token_value_xx "
            "Bearer EAAG_unittest_whatsapp_token_value_xx "
            "WHATSAPP_TO=919800000000"
        )
        out = error_log.redact(raw)
        self.assertNotIn("sk-or-v1-unittest-openrouter-key", out)
        self.assertNotIn("AAHunittestBotTokenValueXX", out)
        self.assertNotIn("-1001234567890", out)
        self.assertNotIn("gsk_unittest_groq_key", out)
        self.assertNotIn("new1_unittest_twitterapi_io_key", out)
        self.assertNotIn("bt_live_unittest_blueticks_key_xx", out)
        self.assertNotIn("+919800000000", out)
        self.assertNotIn("+61452402793", out)
        self.assertNotIn("2026-09-15", out)
        self.assertNotIn("EAAG_unittest_whatsapp_token_value_xx", out)
        self.assertNotIn("919800000000", out)
        self.assertIn("[redacted]", out)


class JournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "errors.log"
        self.journal = self.root / "ERROR_LOG.md"
        self.when = datetime(2026, 8, 26, 13, 45, tzinfo=IST)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_stub_then_recovered_latest_daily_run_only(self) -> None:
        error_log.record_job_failure(
            "daily_run",
            "ValueError: boom sk-or-v1-should-not-appear-in-files",
            traceback_text="Traceback (most recent call last):\nValueError: boom",
            runtime_log=self.runtime,
            journal=self.journal,
            when=self.when,
        )
        text = self.journal.read_text(encoding="utf-8")
        runtime = self.runtime.read_text(encoding="utf-8")
        self.assertIn("**Status:** open stub", text)
        self.assertIn("**Pipeline:** daily_run", text)
        self.assertNotIn("sk-or-v1-should-not-appear-in-files", text)
        self.assertNotIn("sk-or-v1-should-not-appear-in-files", runtime)
        self.assertIn("ValueError: boom", runtime)

        error_log.record_job_failure(
            "yt_summarize",
            "OpenRouter error (500): upstream",
            traceback_text="OpenRouter error",
            runtime_log=self.runtime,
            journal=self.journal,
            when=self.when,
        )
        later = datetime(2026, 8, 26, 14, 10, tzinfo=IST)
        self.assertTrue(
            error_log.mark_recovered("daily_run", journal=self.journal, when=later)
        )
        text = self.journal.read_text(encoding="utf-8")
        # Newest entry is yt_summarize (still open). The daily_run stub below it is recovered.
        entries = [p for p in text.split("## ") if "**Pipeline:**" in p]
        self.assertGreaterEqual(len(entries), 2)
        self.assertIn("yt_summarize", entries[0])
        self.assertIn("**Status:** open stub", entries[0])
        self.assertIn("daily_run", entries[1])
        self.assertIn("**Status:** recovered", entries[1])
        self.assertIn("not a proven root-cause writeup", entries[1])
        self.assertNotIn("**Status:** open stub", entries[1])

    def test_recover_is_noop_without_open_daily_run_stub(self) -> None:
        error_log.record_job_failure(
            "analyst_brief",
            "BriefError: OpenRouter error (502)",
            traceback_text="BriefError",
            runtime_log=self.runtime,
            journal=self.journal,
            when=self.when,
        )
        self.assertFalse(
            error_log.mark_recovered("daily_run", journal=self.journal, when=self.when)
        )
        text = self.journal.read_text(encoding="utf-8")
        self.assertIn("**Status:** open stub", text)
        self.assertNotIn("**Status:** recovered", text)


if __name__ == "__main__":
    unittest.main()
