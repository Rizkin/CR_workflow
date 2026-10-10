"""Unit tests for IST content-day windows and token_usage.csv upsert."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from token_usage import (
    IST,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_PRICE_IN_PER_M,
    DEFAULT_PRICE_OUT_PER_M,
    current_usage,
    flush_usage_to_csv,
    in_ist_window,
    ist_content_days,
    ist_content_window,
    ist_morning_log_stamp,
    ist_yesterday_window,
    parse_usage_counts,
    prices_for_model,
    record_llm_usage,
    record_openrouter_usage,
    reset_usage,
    usd_est,
    upsert_token_row,
)


class IstWindowTests(unittest.TestCase):
    def test_default_lookback_is_one_day(self) -> None:
        self.assertEqual(DEFAULT_LOOKBACK_DAYS, 1)

    def test_seven_am_covers_the_previous_ist_calendar_day(self) -> None:
        when = datetime(2026, 8, 26, 7, 0, tzinfo=IST)
        start, end, content = ist_yesterday_window(when)
        self.assertEqual(content, date(2026, 8, 25))
        self.assertEqual(start, datetime(2026, 8, 25, 0, 0, tzinfo=IST))
        self.assertEqual(end, datetime(2026, 8, 26, 0, 0, tzinfo=IST))
        self.assertEqual(end - start, timedelta(days=1))
        self.assertEqual(content.isoformat(), "2026-08-25")

    def test_explicit_one_day_lookback_still_available(self) -> None:
        when = datetime(2026, 8, 26, 7, 0, tzinfo=IST)
        start, end, content = ist_yesterday_window(when, 1)
        self.assertEqual(content, date(2026, 8, 25))
        self.assertEqual(start, datetime(2026, 8, 25, 0, 0, tzinfo=IST))
        self.assertEqual(end, datetime(2026, 8, 26, 0, 0, tzinfo=IST))

    def test_explicit_multi_day_lookback_still_available(self) -> None:
        when = datetime(2026, 8, 26, 7, 0, tzinfo=IST)
        start, end, content = ist_yesterday_window(when, 2)
        self.assertEqual(content, date(2026, 8, 25))
        self.assertEqual(start, datetime(2026, 8, 24, 0, 0, tzinfo=IST))
        self.assertEqual(end, datetime(2026, 8, 26, 0, 0, tzinfo=IST))
        self.assertEqual(end - start, timedelta(days=2))

    def test_just_after_midnight_ist_still_uses_yesterday(self) -> None:
        when = datetime(2026, 8, 26, 0, 1, tzinfo=IST)
        _, _, content = ist_yesterday_window(when)
        self.assertEqual(content, date(2026, 8, 25))

    def test_utc_evening_before_ist_midnight(self) -> None:
        # 25 Aug 20:00 UTC = 26 Aug 01:30 IST → yesterday is 25 Aug IST
        when = datetime(2026, 8, 25, 20, 0, tzinfo=timezone.utc)
        _, _, content = ist_yesterday_window(when)
        self.assertEqual(content, date(2026, 8, 25))

    def test_one_day_listing_bounds_inclusive_start_exclusive_end(self) -> None:
        start, end = ist_content_window(date(2026, 8, 25))
        self.assertEqual(start, datetime(2026, 8, 25, 0, 0, tzinfo=IST))
        self.assertEqual(end, datetime(2026, 8, 26, 0, 0, tzinfo=IST))
        cases = {
            datetime(2026, 8, 25, 0, 0, tzinfo=IST): "in",
            datetime(2026, 8, 25, 23, 59, 59, tzinfo=IST): "in",
            datetime(2026, 8, 26, 0, 0, tzinfo=IST): "too_new",
            datetime(2026, 8, 24, 23, 59, 59, tzinfo=IST): "too_old",
            datetime(2026, 8, 24, 0, 0, tzinfo=IST): "too_old",
        }
        for dt, expected in cases.items():
            with self.subTest(dt=dt):
                self.assertEqual(in_ist_window(dt, start, end), expected)

    def test_two_day_window_bounds_when_overridden(self) -> None:
        start, end = ist_content_window(date(2026, 8, 25), 2)
        self.assertEqual(start, datetime(2026, 8, 24, 0, 0, tzinfo=IST))
        self.assertEqual(end, datetime(2026, 8, 26, 0, 0, tzinfo=IST))
        self.assertEqual(in_ist_window(datetime(2026, 8, 24, 0, 0, tzinfo=IST), start, end), "in")
        self.assertEqual(
            in_ist_window(datetime(2026, 8, 23, 23, 59, 59, tzinfo=IST), start, end),
            "too_old",
        )

    def test_content_days_cover_the_whole_window(self) -> None:
        self.assertEqual(ist_content_days(date(2026, 8, 25)), [date(2026, 8, 25)])
        self.assertEqual(ist_content_days(date(2026, 8, 25), 1), [date(2026, 8, 25)])
        self.assertEqual(
            ist_content_days(date(2026, 8, 25), 2),
            [date(2026, 8, 24), date(2026, 8, 25)],
        )
        self.assertEqual(
            ist_content_days(date(2026, 3, 1), 3),
            [date(2026, 2, 27), date(2026, 2, 28), date(2026, 3, 1)],
        )

    def test_utc_timestamp_compared_in_ist(self) -> None:
        start, end = ist_content_window(date(2026, 8, 25))
        utc = timezone.utc
        # 25 Aug 20:00 UTC = 26 Aug 01:30 IST → past the end of the window
        self.assertEqual(
            in_ist_window(datetime(2026, 8, 25, 20, 0, tzinfo=utc), start, end),
            "too_new",
        )
        # 24 Aug 20:00 UTC = 25 Aug 01:30 IST → inside the 1-day window
        self.assertEqual(
            in_ist_window(datetime(2026, 8, 24, 20, 0, tzinfo=utc), start, end),
            "in",
        )
        # 24 Aug 18:00 UTC = 24 Aug 23:30 IST → just before the window opens
        self.assertEqual(
            in_ist_window(datetime(2026, 8, 24, 18, 0, tzinfo=utc), start, end),
            "too_old",
        )

    def test_log_stamp_is_run_morning_not_content_day(self) -> None:
        when = datetime(2026, 8, 26, 7, 0, tzinfo=IST)
        self.assertEqual(ist_morning_log_stamp(when), "20260826")


class UsdAndCsvTests(unittest.TestCase):
    def test_haiku_list_price_math(self) -> None:
        self.assertEqual(DEFAULT_PRICE_IN_PER_M, 0.10)
        self.assertEqual(DEFAULT_PRICE_OUT_PER_M, 0.50)
        self.assertAlmostEqual(usd_est(1_000_000, 0), 0.10)
        self.assertAlmostEqual(usd_est(0, 1_000_000), 0.50)
        self.assertAlmostEqual(usd_est(1000, 200), 0.0002)

    def test_qwen_flash_and_free_slug_prices(self) -> None:
        self.assertEqual(prices_for_model("qwen/qwen3.5-flash-02-23"), (0.065, 0.26))
        self.assertAlmostEqual(usd_est(1_000_000, 0, model="qwen/qwen3.5-flash-02-23"), 0.065)
        self.assertAlmostEqual(usd_est(0, 1_000_000, model="qwen/qwen3.5-flash-02-23"), 0.26)
        self.assertEqual(prices_for_model("openrouter/free"), (0.0, 0.0))
        self.assertEqual(prices_for_model("nvidia/nemotron-3-ultra-550b-a55b:free"), (0.0, 0.0))
        reset_usage()
        record_openrouter_usage(
            {"usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}},
            model="qwen/qwen3.5-flash-02-23",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token_usage.csv"
            row = flush_usage_to_csv(date(2026, 10, 9), csv_path=path)
            self.assertEqual(row["usd_est"], "0.065000")
        reset_usage()

    def test_upsert_adds_on_same_ist_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token_usage.csv"
            first = upsert_token_row(
                path,
                date_iso="2026-08-25",
                prompt_delta=1000,
                completion_delta=200,
                model="anthropic/claude-haiku-4.5",
            )
            self.assertEqual(first["prompt_tokens"], "1000")
            self.assertEqual(first["completion_tokens"], "200")
            self.assertEqual(first["total_tokens"], "1200")
            self.assertEqual(first["usd_est"], "0.000200")
            second = upsert_token_row(
                path,
                date_iso="2026-08-25",
                prompt_delta=500,
                completion_delta=100,
                model="anthropic/claude-haiku-4.5",
            )
            self.assertEqual(second["prompt_tokens"], "1500")
            self.assertEqual(second["completion_tokens"], "300")
            self.assertEqual(second["total_tokens"], "1800")
            self.assertEqual(second["usd_est"], "0.000300")
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count("2026-08-25"), 1)
            self.assertIn("date,prompt_tokens,completion_tokens,total_tokens,usd_est,model", text)

    def test_upsert_zero_creates_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token_usage.csv"
            row = upsert_token_row(
                path,
                date_iso="2026-08-25",
                prompt_delta=0,
                completion_delta=0,
                model="",
            )
            self.assertEqual(row["prompt_tokens"], "0")
            self.assertEqual(row["total_tokens"], "0")
            self.assertEqual(row["usd_est"], "0.000000")
            self.assertTrue(path.is_file())

    def test_record_from_openrouter_usage_then_flush(self) -> None:
        reset_usage()
        record_openrouter_usage(
            {"usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}},
            model="anthropic/claude-haiku-4.5",
        )
        record_openrouter_usage(
            {"usage": {"prompt_tokens": 3, "completion_tokens": 1}},
            model="anthropic/claude-haiku-4.5",
        )
        prompt, completion, model = current_usage()
        self.assertEqual(prompt, 13)
        self.assertEqual(completion, 5)
        self.assertEqual(model, "anthropic/claude-haiku-4.5")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token_usage.csv"
            row = flush_usage_to_csv(date(2026, 8, 25), csv_path=path)
            self.assertEqual(row["prompt_tokens"], "13")
            self.assertEqual(row["completion_tokens"], "5")
        reset_usage()

    def test_missing_usage_is_ignored(self) -> None:
        reset_usage()
        record_openrouter_usage({"choices": []}, model="x")
        self.assertEqual(current_usage()[0], 0)
        reset_usage()

    def test_ollama_usage_fields_and_zero_usd(self) -> None:
        reset_usage()
        self.assertEqual(
            parse_usage_counts(
                {"prompt_eval_count": 40, "eval_count": 8},
                backend="ollama",
            ),
            (40, 8),
        )
        record_llm_usage(
            {"prompt_eval_count": 40, "eval_count": 8},
            model="qwen2.5:7b",
            backend="ollama",
        )
        prompt, completion, model = current_usage()
        self.assertEqual(prompt, 40)
        self.assertEqual(completion, 8)
        self.assertEqual(model, "qwen2.5:7b")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token_usage.csv"
            row = flush_usage_to_csv(date(2026, 8, 25), csv_path=path)
            self.assertEqual(row["prompt_tokens"], "40")
            self.assertEqual(row["completion_tokens"], "8")
            self.assertEqual(row["usd_est"], "0.000000")
        reset_usage()


class FailurePingCopyTests(unittest.TestCase):
    def test_message_has_no_secret_shaped_values(self) -> None:
        from daily_run import format_failure_ping

        msg = format_failure_ping(
            content_day=date(2026, 8, 25),
            log_name="daily_20260826.log",
            detail="OpenRouter error (401)",
        )
        self.assertIn("CR_workflow daily brief failed", msg)
        self.assertIn("2026-08-25", msg)
        self.assertNotIn("sk-", msg)
        self.assertNotIn("Bearer", msg)
        self.assertNotIn("OPENROUTER_API_KEY", msg)


if __name__ == "__main__":
    unittest.main()
