"""Unit tests for Ollama LLM client (mocked; no live scrape)."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import llm_client
from token_usage import current_usage, record_llm_usage, reset_usage

# llm_client calls load_dotenv() at import, so the operator's real .env is
# already in os.environ. These knobs are read per call, so tests that assert
# on the built-in defaults must start from a cleared environment.
ENV_KNOBS = ("LLM_BACKEND", "OLLAMA_NUM_CTX", "OLLAMA_NUM_GPU", "OLLAMA_THINK")


class _Resp:
    def __init__(self, payload: dict, status: int = 200, text: str = "") -> None:
        self._payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = text or ""
        self.headers: dict[str, str] = {}

    def json(self) -> dict:
        return self._payload


class OllamaChatTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ENV_KNOBS:
            os.environ.pop(name, None)
        llm_client.reset_backend()
        reset_usage()
        self._saved_or_key = llm_client.OPENROUTER_API_KEY

    def tearDown(self) -> None:
        llm_client.reset_backend()
        reset_usage()
        llm_client.OPENROUTER_API_KEY = self._saved_or_key

    def test_ollama_chat_records_prompt_eval_and_eval_count(self) -> None:
        payload = {
            "message": {"role": "assistant", "content": "pong"},
            "prompt_eval_count": 12,
            "eval_count": 4,
        }
        with patch.object(llm_client, "resolve_backend", return_value="ollama"):
            with patch.object(llm_client.requests, "post", return_value=_Resp(payload)) as post:
                text = llm_client.chat("sys", "ping", "qwen2.5:7b", max_tokens=32, temperature=0.0)
        self.assertEqual(text, "pong")
        body = post.call_args.kwargs.get("json") or post.call_args[1].get("json")
        if body is None:
            body = post.call_args.kwargs["json"]
        self.assertFalse(body.get("stream", True))
        self.assertFalse(body.get("think", True))
        self.assertEqual(body["options"]["num_predict"], 32)
        self.assertEqual(body["options"]["num_ctx"], llm_client.DEFAULT_OLLAMA_NUM_CTX)
        self.assertEqual(body["options"]["num_gpu"], llm_client.DEFAULT_OLLAMA_NUM_GPU)
        self.assertEqual(llm_client.DEFAULT_OLLAMA_NUM_CTX, 16384)
        self.assertNotIn("think", body.get("options") or {})
        self.assertNotIn("format", body.get("options") or {})
        self.assertEqual(body["options"]["repeat_penalty"], 1.0)
        self.assertEqual(body["options"]["presence_penalty"], 0.3)
        self.assertEqual(body["options"]["seed"], 7)
        prompt, completion, model = current_usage()
        self.assertEqual(prompt, 12)
        self.assertEqual(completion, 4)
        self.assertIn("qwen2.5:7b", model)

    def test_ollama_options_honor_env_ctx_and_gpu(self) -> None:
        with patch.dict(
            llm_client.os.environ,
            {"OLLAMA_NUM_CTX": "8192", "OLLAMA_NUM_GPU": "7"},
            clear=False,
        ):
            opts = llm_client.ollama_generate_options(max_tokens=8, temperature=0.1)
        self.assertEqual(opts["num_ctx"], 8192)
        self.assertEqual(opts["num_gpu"], 7)
        self.assertEqual(opts["num_predict"], 8)

    def test_json_mode_keeps_think_false_even_if_env_think_on(self) -> None:
        payload = {
            "message": {"content": '{"ok":true}'},
            "prompt_eval_count": 1,
            "eval_count": 1,
        }
        with patch.dict(
            llm_client.os.environ,
            {"OLLAMA_THINK": "true"},
            clear=False,
        ):
            with patch.object(llm_client, "resolve_backend", return_value="ollama"):
                with patch.object(llm_client.requests, "post", return_value=_Resp(payload)) as post:
                    llm_client.chat("sys", "user", json_mode=True)
        body = post.call_args.kwargs["json"]
        self.assertFalse(body.get("think", True))
        self.assertEqual(body.get("format"), "json")

    def test_summary_think_env_sends_true_then_retries_false_on_empty_content(self) -> None:
        empty = _Resp({"message": {"content": "", "thinking": "hidden"}, "prompt_eval_count": 2, "eval_count": 4})
        filled = _Resp({"message": {"content": "tldr"}, "prompt_eval_count": 2, "eval_count": 4})
        with patch.dict(llm_client.os.environ, {"OLLAMA_THINK": "true"}, clear=False):
            with patch.object(llm_client, "resolve_backend", return_value="ollama"):
                with patch.object(llm_client.requests, "post", side_effect=[empty, filled]) as post:
                    text = llm_client.chat("sys", "summarize this")
        self.assertEqual(text, "tldr")
        first = post.call_args_list[0].kwargs["json"]
        second = post.call_args_list[1].kwargs["json"]
        self.assertTrue(first.get("think"))
        self.assertFalse(second.get("think"))
        self.assertNotIn("format", first)

    def test_format_schema_is_top_level_not_in_options(self) -> None:
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        payload = {
            "message": {"content": '{"ok":true}'},
            "prompt_eval_count": 1,
            "eval_count": 1,
        }
        with patch.object(llm_client, "resolve_backend", return_value="ollama"):
            with patch.object(llm_client.requests, "post", return_value=_Resp(payload)) as post:
                llm_client.chat("sys", "user", format=schema)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body.get("format"), schema)
        self.assertFalse(body.get("think", True))
        self.assertNotIn("format", body.get("options") or {})
        self.assertNotIn("think", body.get("options") or {})
        self.assertEqual(body["options"]["temperature"], 0.0)

    def test_assert_fits_context_raises_when_prompt_overflows(self) -> None:
        huge = "word " * 20000
        with self.assertRaises(llm_client.LlmError):
            llm_client.assert_fits_context(huge, 16384, num_predict=900)

    def test_assert_fits_context_ok_for_short_prompt(self) -> None:
        llm_client.assert_fits_context("hello there", 16384, num_predict=900)

    def test_json_mode_sets_ollama_format(self) -> None:
        payload = {
            "message": {"content": '{"ok":true}'},
            "prompt_eval_count": 1,
            "eval_count": 1,
        }
        with patch.object(llm_client, "resolve_backend", return_value="ollama"):
            with patch.object(llm_client.requests, "post", return_value=_Resp(payload)) as post:
                llm_client.chat("sys", "user", json_mode=True)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body.get("format"), "json")

    def test_preflight_fails_clearly_when_ollama_down_without_fallback_key(self) -> None:
        with patch.dict(
            llm_client.os.environ,
            {"LLM_BACKEND": "ollama", "OPENROUTER_API_KEY": ""},
            clear=False,
        ):
            llm_client.OPENROUTER_API_KEY = ""
            llm_client.reset_backend()
            with patch.object(
                llm_client,
                "ensure_ollama_running",
                return_value=(False, "Ollama not reachable at http://127.0.0.1:11434 (ConnectionError)"),
            ):
                with self.assertRaises(llm_client.LlmError) as ctx:
                    llm_client.preflight_llm()
        msg = str(ctx.exception)
        self.assertIn("Ollama not reachable", msg)
        self.assertIn("OPENROUTER_API_KEY", msg)
        self.assertNotIn("sk-", msg)
        self.assertNotIn("Bearer", msg)

    def test_fallback_to_openrouter_when_ollama_health_fails_and_key_set(self) -> None:
        or_payload = {
            "choices": [{"message": {"content": "from-or"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }
        with patch.dict(
            llm_client.os.environ,
            {"LLM_BACKEND": "ollama", "OPENROUTER_API_KEY": "sk-or-unittest-not-real"},
            clear=False,
        ):
            llm_client.OPENROUTER_API_KEY = "sk-or-unittest-not-real"
            llm_client.reset_backend()
            with patch.object(
                llm_client,
                "ensure_ollama_running",
                return_value=(False, "Ollama not reachable"),
            ):
                backend = llm_client.resolve_backend(force=True)
            self.assertEqual(backend, "openrouter")
            with patch.object(llm_client.requests, "post", return_value=_Resp(or_payload)):
                text = llm_client.chat("s", "u")
        self.assertEqual(text, "from-or")

    def test_ensure_ollama_starts_app_then_reports_up(self) -> None:
        pings = [
            (False, "Ollama not reachable at http://127.0.0.1:11434 (ConnectionError)"),
            (False, "Ollama not reachable at http://127.0.0.1:11434 (ConnectionError)"),
            (True, "Ollama ok (qwen3.5:2b at http://127.0.0.1:11434)"),
        ]
        fake = r"C:\Users\rizwa\AppData\Local\Programs\Ollama\ollama app.exe"
        with patch.object(llm_client, "ollama_healthy", side_effect=pings):
            with patch.object(llm_client, "resolve_ollama_app", return_value=fake):
                with patch.object(llm_client, "_launch_ollama") as launch:
                    ok, detail = llm_client.ensure_ollama_running(wait=5, interval=0)
        self.assertTrue(ok)
        self.assertIn("Ollama ok", detail)
        launch.assert_called_once_with(fake)
        self.assertNotIn("sk-", detail)
        self.assertNotIn("Bearer", detail)

    def test_tags_detect_qwen_model(self) -> None:
        tags = {"models": [{"name": "qwen2.5:7b"}, {"name": "other:latest"}]}
        self.assertTrue(llm_client.ollama_has_model(tags, "qwen2.5:7b"))
        self.assertTrue(llm_client.ollama_has_model(tags, "qwen2.5:7b:latest"))
        self.assertFalse(llm_client.ollama_has_model(tags, "missing"))


class TokenParseTests(unittest.TestCase):
    def test_parse_ollama_fields(self) -> None:
        reset_usage()
        record_llm_usage(
            {"prompt_eval_count": 100, "eval_count": 20, "message": {"content": "x"}},
            model="qwen2.5:7b",
            backend="ollama",
        )
        self.assertEqual(current_usage()[0], 100)
        self.assertEqual(current_usage()[1], 20)
        reset_usage()


if __name__ == "__main__":
    unittest.main()
