"""Unit tests for Blueticks WhatsApp brief delivery. HTTP is mocked; no live send."""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import whatsapp_send as wa
from token_usage import IST

KEY = "bt_live_unittest_blueticks_key_xx"
TO = "+919800000000"
ENCODED_TO = "%2B919800000000"
SEND_URL = f"https://api.blueticks.co/v1/scheduled-messages/{ENCODED_TO}"


class _Resp:
    def __init__(self, payload: dict, status: int = 200, text: str = "") -> None:
        self._payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = text or ""

    def json(self) -> dict:
        return self._payload


def _env(**extra: str) -> dict[str, str]:
    base = {
        "BLUETICKS_API_KEY": KEY,
        "BLUETICKS_TO": TO,
    }
    base.update(extra)
    return base


class ConfigTests(unittest.TestCase):
    def test_configured_requires_key_and_to(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(wa.configured())
            self.assertFalse(wa.missing_recipient())
        with patch.dict(
            os.environ,
            {"BLUETICKS_API_KEY": KEY},
            clear=True,
        ):
            self.assertFalse(wa.configured())
            self.assertTrue(wa.missing_recipient())
        with patch.dict(os.environ, _env(), clear=True):
            self.assertTrue(wa.configured())
            self.assertFalse(wa.missing_recipient())

    def test_normalize_to_keeps_plus_and_strips_spaces(self) -> None:
        self.assertEqual(wa._normalize_to("+91 98000-00000"), "+919800000000")
        self.assertEqual(wa._normalize_to("919800000000"), "+919800000000")
        self.assertEqual(wa._normalize_to(""), "")
        self.assertEqual(wa._normalize_to("   "), "")

    def test_to_override_only_on_ist_override_date(self) -> None:
        india = "+917406633626"
        au = "+61452402793"
        env = {
            "BLUETICKS_API_KEY": KEY,
            "BLUETICKS_TO": india,
            "BLUETICKS_TO_OVERRIDE": au,
            "BLUETICKS_TO_OVERRIDE_DATE": "2026-09-15",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                wa._resolve_to(datetime(2026, 9, 15, 7, 0, tzinfo=IST)),
                au,
            )
            self.assertEqual(wa.masked_to(datetime(2026, 9, 15, 7, 0, tzinfo=IST)), "...2793")
            for day in (16, 17, 18):
                when = datetime(2026, 9, day, 7, 0, tzinfo=IST)
                self.assertEqual(wa._resolve_to(when), india, msg=f"IST 2026-09-{day:02d}")
            self.assertEqual(
                wa.masked_to(datetime(2026, 9, 18, 7, 0, tzinfo=IST)),
                "...3626",
            )
            # 15 Sep 18:30 UTC is already 16 Sep 00:00 IST — not the override day.
            utc_15_evening = datetime(2026, 9, 15, 18, 30, tzinfo=timezone.utc)
            self.assertEqual(wa._resolve_to(utc_15_evening), india)

    def test_override_without_date_stays_on_default(self) -> None:
        env = {
            "BLUETICKS_API_KEY": KEY,
            "BLUETICKS_TO": "+917406633626",
            "BLUETICKS_TO_OVERRIDE": "+61452402793",
            "BLUETICKS_TO_OVERRIDE_DATE": "",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                wa._resolve_to(datetime(2026, 9, 15, 7, 0, tzinfo=IST)),
                "+917406633626",
            )

    def test_dotenv_file_clears_leftover_process_override(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_path = Path(tmp.name) / ".env"
        env_path.write_text(
            "BLUETICKS_TO=+917406633626\n"
            "BLUETICKS_TO_OVERRIDE=\n"
            "BLUETICKS_TO_OVERRIDE_DATE=\n",
            encoding="utf-8",
        )
        leftover = {
            "BLUETICKS_API_KEY": KEY,
            "BLUETICKS_TO": "+61452402793",
            "BLUETICKS_TO_OVERRIDE": "+61452402793",
            "BLUETICKS_TO_OVERRIDE_DATE": "2026-09-15",
        }
        with patch.dict(os.environ, leftover, clear=True):
            wa.apply_dotenv_recipient_vars(env_path)
            self.assertEqual(wa._resolve_to(datetime(2026, 9, 18, 7, 0, tzinfo=IST)), "+917406633626")
            self.assertEqual((os.getenv("BLUETICKS_TO_OVERRIDE") or ""), "")


class SendDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "analyst-brief-2026-09-13.docx"
        self.path.write_bytes(b"PK\x03\x04fake-brief-docx")
        env = patch.dict(os.environ, _env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.runtime = patch.object(wa, "append_runtime_error")
        self.runtime_mock = self.runtime.start()
        self.addCleanup(self.runtime.stop)
        sleep_guard = patch.object(wa.time, "sleep")
        sleep_guard.start()
        self.addCleanup(sleep_guard.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_skip_when_env_missing_does_not_http(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(wa.requests, "post") as post:
                status = wa.send_brief_document(self.path, "Analyst brief 2026-09-13")
        self.assertEqual(status, wa.SKIPPED)
        post.assert_not_called()

    def test_skip_when_to_empty_does_not_http(self) -> None:
        with patch.dict(
            os.environ,
            {"BLUETICKS_API_KEY": KEY, "BLUETICKS_TO": ""},
            clear=True,
        ):
            self.assertTrue(wa.missing_recipient())
            with patch.object(wa.requests, "post") as post:
                status = wa.send_brief_document(self.path, "Analyst brief 2026-09-13")
        self.assertEqual(status, wa.SKIPPED)
        post.assert_not_called()

    def test_posts_media_document_with_base64(self) -> None:
        def fake_post(url, **kwargs):
            return _Resp({"success": True, "data": {"id": "msg_1"}})

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            status = wa.send_brief_document(self.path, "Analyst brief 2026-09-13")
        self.assertEqual(status, wa.SENT)
        self.assertEqual(post.call_count, 1)
        url, kwargs = post.call_args.args[0], post.call_args.kwargs
        self.assertEqual(url, SEND_URL)
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {KEY}")
        payload = kwargs["json"]
        self.assertEqual(payload["type"], "media")
        self.assertEqual(payload["mediaKind"], "document")
        self.assertEqual(payload["mediaFilename"], self.path.name)
        self.assertEqual(payload["text"], "Analyst brief 2026-09-13")
        self.assertEqual(
            payload["mediaBase64"],
            base64.b64encode(self.path.read_bytes()).decode("ascii"),
        )
        self.assertNotIn("mediaUrl", payload)
        self.runtime_mock.assert_not_called()

    def test_plus_prefix_is_url_encoded_in_path(self) -> None:
        os.environ["BLUETICKS_TO"] = "+919800000000"

        def fake_post(url, **kwargs):
            return _Resp({"success": True, "data": {"id": "msg_1"}})

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            self.assertEqual(wa.send_brief_document(self.path, "cap"), wa.SENT)
        self.assertEqual(post.call_args.args[0], SEND_URL)

    def test_media_4xx_falls_back_to_truncated_text(self) -> None:
        long_body = "x" * 5000
        self.path.with_suffix(".md").write_text(long_body, encoding="utf-8")
        calls: list[dict] = []

        def fake_post(url, **kwargs):
            calls.append({"url": url, **kwargs})
            if kwargs.get("json", {}).get("type") == "media":
                return _Resp(
                    {"success": False, "error": "unsupported type"},
                    status=400,
                    text="unsupported type",
                )
            return _Resp({"success": True, "data": {"id": "msg_text"}})

        with patch.object(wa.requests, "post", side_effect=fake_post):
            status = wa.send_brief_document(self.path, "Analyst brief 2026-09-13")
        self.assertEqual(status, wa.SENT_TEXT)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["json"]["type"], "text")
        body = calls[1]["json"]["text"]
        self.assertLessEqual(len(body), wa.WHATSAPP_TEXT_LIMIT)
        self.assertIn("full file on disk", body)
        self.assertIn(self.path.name, body)
        self.runtime_mock.assert_not_called()

    def test_media_5xx_does_not_text_fallback(self) -> None:
        def fake_post(url, **kwargs):
            return _Resp({"error": "upstream"}, status=502, text="bad gateway")

        sleeps: list[float] = []
        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.FAILED)
        self.assertEqual(post.call_count, 4)
        self.assertEqual(sleeps, [600.0, 600.0, 600.0])
        self.assertTrue(all(c.kwargs.get("json", {}).get("type") == "media" for c in post.call_args_list))
        self.runtime_mock.assert_called()

    def test_send_failure_does_not_raise_or_log_key(self) -> None:
        def fake_post(url, **kwargs):
            return _Resp({"error": {"message": "boom"}}, status=401)

        with patch.object(wa.requests, "post", side_effect=fake_post):
            status = wa.send_brief_document(self.path, "cap")
        self.assertEqual(status, wa.FAILED)
        self.runtime_mock.assert_called()
        for args, kwargs in self.runtime_mock.call_args_list:
            blob = " ".join(str(a) for a in args) + " " + " ".join(
                str(v) for v in kwargs.values()
            )
            self.assertNotIn(KEY, blob)

    def test_send_logs_last4_not_full_number(self) -> None:
        def fake_post(url, **kwargs):
            return _Resp({"success": True, "data": {"id": "msg_1"}})

        with patch.object(wa.requests, "post", side_effect=fake_post):
            with patch("builtins.print") as printed:
                status = wa.send_brief_document(self.path, "cap")
        self.assertEqual(status, wa.SENT)
        blob = " ".join(str(c) for c in printed.call_args_list)
        self.assertIn("to=...0000", blob)
        self.assertNotIn(TO, blob)
        self.assertNotIn("9800000000", blob)

    def test_18_sep_posts_to_india_not_au_override(self) -> None:
        india = "+917406633626"
        env = {
            "BLUETICKS_API_KEY": KEY,
            "BLUETICKS_TO": india,
            "BLUETICKS_TO_OVERRIDE": "+61452402793",
            "BLUETICKS_TO_OVERRIDE_DATE": "2026-09-15",
        }
        india_url = (
            "https://api.blueticks.co/v1/scheduled-messages/%2B917406633626"
        )

        def fake_post(url, **kwargs):
            return _Resp({"success": True, "data": {"id": "msg_1"}})

        with patch.dict(os.environ, env, clear=True):
            with patch(
                "whatsapp_send.ist_now",
                return_value=datetime(2026, 9, 18, 7, 0, tzinfo=IST),
            ):
                with patch.object(wa.requests, "post", side_effect=fake_post) as post:
                    status = wa.send_brief_document(self.path, "cap")
        self.assertEqual(status, wa.SENT)
        self.assertEqual(post.call_args.args[0], india_url)


class RetryDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "analyst-brief-2026-09-13.docx"
        self.path.write_bytes(b"PK\x03\x04fake-brief-docx")
        env = patch.dict(os.environ, _env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.runtime = patch.object(wa, "append_runtime_error")
        self.runtime_mock = self.runtime.start()
        self.addCleanup(self.runtime.stop)
        sleep_guard = patch.object(wa.time, "sleep")
        sleep_guard.start()
        self.addCleanup(sleep_guard.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_first_attempt_success_no_sleep_no_extra_posts(self) -> None:
        sleeps: list[float] = []

        def fake_post(url, **kwargs):
            return _Resp({"success": True, "data": {"id": "msg_1"}})

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.SENT)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(sleeps, [])
        self.runtime_mock.assert_not_called()

    def test_fail_fail_success_two_sleeps_then_stop(self) -> None:
        sleeps: list[float] = []
        n = {"i": 0}

        def fake_post(url, **kwargs):
            n["i"] += 1
            if n["i"] == 1:
                return _Resp({"error": "upstream"}, status=502, text="bad gateway")
            if n["i"] == 2:
                return _Resp(
                    {"success": False, "error": "No WhatsApp engine is connected"}
                )
            return _Resp({"success": True, "data": {"id": "msg_ok"}})

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            with patch("builtins.print") as printed:
                status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.SENT)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleeps, [600.0, 600.0])
        blob = " ".join(str(c) for c in printed.call_args_list)
        self.assertIn("send failed (attempt 1/4)", blob)
        self.assertIn("retrying in 600s", blob)
        self.assertIn("send failed (attempt 2/4)", blob)
        self.assertEqual(blob.count("sending document to=...0000"), 3)
        self.assertNotIn("attempt 3/4", blob)
        self.assertNotIn(KEY, blob)
        self.runtime_mock.assert_not_called()

    def test_four_transient_failures_then_overall_failure(self) -> None:
        sleeps: list[float] = []
        n = {"i": 0}

        def fake_post(url, **kwargs):
            n["i"] += 1
            if n["i"] == 1:
                raise wa.requests.Timeout("read timed out")
            if n["i"] == 2:
                raise wa.requests.ConnectionError("connection reset")
            if n["i"] == 3:
                return _Resp(
                    {"success": False, "error": "No WhatsApp engine is connected"}
                )
            return _Resp({"error": "upstream"}, status=503, text="unavailable")

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            with patch("builtins.print") as printed:
                status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.FAILED)
        self.assertEqual(post.call_count, 4)
        self.assertEqual(sleeps, [600.0, 600.0, 600.0])
        blob = " ".join(str(c) for c in printed.call_args_list)
        self.assertIn("send failed (attempt 1/4)", blob)
        self.assertIn("send failed (attempt 2/4)", blob)
        self.assertIn("send failed (attempt 3/4)", blob)
        self.assertNotIn("attempt 4/4", blob)
        self.assertIn("retrying in 600s", blob)
        self.assertEqual(blob.count("sending document to=...0000"), 4)
        self.assertNotIn(KEY, blob)
        self.runtime_mock.assert_called()
        for args, kwargs in self.runtime_mock.call_args_list:
            logged = " ".join(str(a) for a in args) + " " + " ".join(
                str(v) for v in kwargs.values()
            )
            self.assertNotIn(KEY, logged)

    def test_4xx_does_not_retry_document(self) -> None:
        sleeps: list[float] = []
        calls: list[str] = []

        def fake_post(url, **kwargs):
            kind = kwargs.get("json", {}).get("type")
            calls.append(kind)
            if kind == "media":
                return _Resp(
                    {"success": False, "error": "unsupported type"},
                    status=400,
                    text="unsupported type",
                )
            return _Resp({"success": True, "data": {"id": "msg_text"}})

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.SENT_TEXT)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(calls, ["media", "text"])
        self.assertEqual(sleeps, [])

    def test_missing_key_does_not_retry(self) -> None:
        sleeps: list[float] = []
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(wa.requests, "post") as post:
                status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.SKIPPED)
        post.assert_not_called()
        self.assertEqual(sleeps, [])

    def test_injected_delay_env_is_used(self) -> None:
        sleeps: list[float] = []
        os.environ["WHATSAPP_RETRY_DELAY_SEC"] = "12"

        def fake_post(url, **kwargs):
            return _Resp({"error": "upstream"}, status=502, text="bad gateway")

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            with patch("builtins.print") as printed:
                status = wa.send_brief_document(self.path, "cap", sleep=sleeps.append)
        self.assertEqual(status, wa.FAILED)
        self.assertEqual(post.call_count, 4)
        self.assertEqual(sleeps, [12.0, 12.0, 12.0])
        blob = " ".join(str(c) for c in printed.call_args_list)
        self.assertIn("retrying in 12s", blob)
        self.assertNotIn("retrying in 600s", blob)


class SendTextTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, _env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        runtime = patch.object(wa, "append_runtime_error")
        runtime.start()
        self.addCleanup(runtime.stop)

    def test_skip_when_not_configured(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(wa.requests, "post") as post:
                self.assertEqual(wa.send_text("job failed"), wa.SKIPPED)
        post.assert_not_called()

    def test_posts_text_payload(self) -> None:
        def fake_post(url, **kwargs):
            return _Resp({"success": True, "data": {"id": "msg_ping"}})

        with patch.object(wa.requests, "post", side_effect=fake_post) as post:
            status = wa.send_text("CR_workflow daily brief failed for 2026-09-13.")
        self.assertEqual(status, wa.SENT)
        self.assertEqual(post.call_args.args[0], SEND_URL)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["type"], "text")
        self.assertIn("failed", payload["text"])
        self.assertNotIn("to", payload)


class TruncateTests(unittest.TestCase):
    def test_short_text_unchanged(self) -> None:
        self.assertEqual(wa._truncate_brief_text("hi", "f.md"), "hi")

    def test_long_text_fits_limit_and_names_file(self) -> None:
        out = wa._truncate_brief_text("n" * 9000, "analyst-brief-2026-09-13.docx")
        self.assertLessEqual(len(out), wa.WHATSAPP_TEXT_LIMIT)
        self.assertTrue(out.endswith("analyst-brief-2026-09-13.docx]"))

    def test_docx_fallback_uses_sibling_md_not_zip_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / "analyst-brief-2026-09-13.docx"
            docx.write_bytes(b"PK\x03\x04binary")
            md = docx.with_suffix(".md")
            md.write_text("# Brief\n\nHello from the desk.\n", encoding="utf-8")
            body = wa._brief_text_for_fallback(docx)
            self.assertIn("Hello from the desk.", body)
            self.assertNotIn("PK", body)
            lone = Path(tmp) / "lone.docx"
            lone.write_bytes(b"PK\x03\x04binary")
            note = wa._brief_text_for_fallback(lone)
            self.assertIn("lone.docx", note)
            self.assertNotIn("PK\x03\x04", note)


if __name__ == "__main__":
    unittest.main()
