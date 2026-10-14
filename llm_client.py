"""Shared LLM client: Ollama first, optional OpenRouter fallback.

Used by yt_summarize.py (summary + digest) and brief_core.py (segment / enrich / BLUF).
Never logs API keys or .env values.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import time
from typing import Any

import requests
from dotenv import load_dotenv

from token_usage import record_llm_usage, record_openrouter_usage

load_dotenv()

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:2b").strip() or "qwen3.5:2b"
OLLAMA_FALLBACK_MODEL = os.getenv("OLLAMA_FALLBACK_MODEL", "qwen3.5:4b").strip() or "qwen3.5:4b"
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-5.5").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


MAX_RETRIES = max(0, _env_int("MAX_RETRIES", 5))
HEALTH_TIMEOUT = max(1.0, _env_float("OLLAMA_HEALTH_TIMEOUT", 5.0))
CHAT_TIMEOUT = max(30.0, _env_float("OLLAMA_CHAT_TIMEOUT", 600.0))
# After wake-from-sleep the Windows app can be "running" with a dead API.
# Preflight starts the desktop app, then polls /api/tags for this long.
OLLAMA_START_WAIT_SEC = 75.0
OLLAMA_START_POLL_SEC = 2.0
# num_gpu is transformer layers on GPU (not GPU utilization). ollama ps
# PROCESSOR % is VRAM vs RAM, not a utilization slider. Summary/JSON options
# use num_ctx 16384 (reasoning quality on 2B, not KV cost). GPU default 99.
DEFAULT_OLLAMA_NUM_CTX = 16384
DEFAULT_OLLAMA_NUM_GPU = 99

# repeat_penalty 1.0 and presence_penalty 0.3 exist to protect verbatim
# number / ticker / name copying. Qwen recommends repetition_penalty=1.0;
# values >1.0 punish re-emitting a CPI print or a ticker. Do not raise
# repeat_penalty; if loops appear, raise presence_penalty toward 1.0 first.
OPTS_SUMMARY: dict[str, Any] = {
    "temperature": 0.15,
    "top_p": 0.9,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 0.3,
    "repeat_penalty": 1.0,
    "num_ctx": 16384,
    "num_predict": 2800,
    "seed": 7,
}
OPTS_JSON: dict[str, Any] = {**OPTS_SUMMARY, "temperature": 0.0, "num_predict": 400}


def ollama_generate_options(
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    json_mode: bool = False,
) -> dict[str, Any]:
    """Chat options sent to Ollama /api/chat. Sampling from OPTS_SUMMARY / OPTS_JSON."""
    opts = dict(OPTS_JSON if json_mode else OPTS_SUMMARY)
    opts["num_gpu"] = max(0, _env_int("OLLAMA_NUM_GPU", DEFAULT_OLLAMA_NUM_GPU))
    if os.getenv("OLLAMA_NUM_CTX", "").strip():
        opts["num_ctx"] = max(512, _env_int("OLLAMA_NUM_CTX", DEFAULT_OLLAMA_NUM_CTX))
    if max_tokens is not None:
        opts["num_predict"] = max_tokens
    if temperature is not None:
        opts["temperature"] = temperature
    return opts


def estimate_prompt_tokens(text: str) -> float:
    return len((text or "").split()) * 1.35 + 200


def assert_fits_context(
    prompt_text: str,
    num_ctx: int,
    *,
    num_predict: int,
) -> None:
    """Raise if the prompt would be silently truncated by Ollama."""
    est = estimate_prompt_tokens(prompt_text)
    room = max(0, int(num_ctx) - int(num_predict))
    if est > room:
        raise LlmError(
            f"prompt ~{int(est)} tokens does not fit num_ctx={num_ctx} "
            f"minus num_predict={num_predict} ({room} tokens of room)"
        )


def ollama_think_enabled(*, json_mode: bool) -> bool:
    """Qwen3 thinking. JSON/brief must stay off; summaries may opt in via OLLAMA_THINK.

    think=true often fills num_predict with a hidden trace and returns empty
    message.content on this model. Prefer non-empty content. Enable thinking
    only for non-JSON calls, and only when OLLAMA_THINK is truthy.
    """
    if json_mode:
        return False
    return _env_bool("OLLAMA_THINK", False)

_resolved_backend: str | None = None


class LlmError(Exception):
    """Expected, user-facing LLM failure (no secrets)."""


class LlmRateLimitError(LlmError):
    """HTTP 429 still failing after retries."""


def _log(msg: str) -> None:
    try:
        print(f"[llm] {msg}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[llm] {fallback}", flush=True)


def reset_backend() -> None:
    """Clear cached backend (tests / new job)."""
    global _resolved_backend
    _resolved_backend = None


def configured_backend() -> str:
    """Env preference only — does not ping Ollama."""
    raw = (os.getenv("LLM_BACKEND") or "ollama").strip().lower()
    if raw in {"openrouter", "or"}:
        return "openrouter"
    return "ollama"


def ollama_tags(base_url: str | None = None) -> dict[str, Any]:
    url = f"{(base_url or OLLAMA_BASE_URL).rstrip('/')}/api/tags"
    r = requests.get(url, timeout=HEALTH_TIMEOUT)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict):
        raise LlmError("Ollama /api/tags returned a non-object.")
    return data


def ollama_has_model(tags: dict[str, Any], model: str) -> bool:
    want = (model or "").strip().lower()
    if not want:
        return False
    want_base = want.removesuffix(":latest")
    models = tags.get("models")
    if not isinstance(models, list):
        return False
    for row in models:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("model") or "").strip().lower()
        if not name:
            continue
        if name == want or name.removesuffix(":latest") == want_base:
            return True
    return False


def ollama_healthy(*, model: str | None = None) -> tuple[bool, str]:
    """Return (ok, detail). Detail never includes secrets."""
    target = (model or OLLAMA_MODEL).strip()
    try:
        tags = ollama_tags()
    except requests.RequestException as e:
        return False, f"Ollama not reachable at {OLLAMA_BASE_URL} ({type(e).__name__})"
    except ValueError:
        return False, f"Ollama at {OLLAMA_BASE_URL} returned invalid JSON from /api/tags"
    except LlmError as e:
        return False, str(e)
    if ollama_has_model(tags, target):
        return True, f"Ollama ok ({target} at {OLLAMA_BASE_URL})"
    fallback = OLLAMA_FALLBACK_MODEL
    if fallback and fallback.lower() != target.lower() and ollama_has_model(tags, fallback):
        return True, f"Ollama ok (fallback {fallback} at {OLLAMA_BASE_URL}; {target!r} not installed)"
    return False, f"Ollama is up but model {target!r} is not installed (ollama pull {target})"


def resolve_ollama_app() -> str | None:
    """Path to the Ollama desktop app (or CLI). OLLAMA_APP wins if it is a file.

    This laptop: C:\\Users\\rizwa\\AppData\\Local\\Programs\\Ollama\\ollama app.exe
    """
    override = (os.getenv("OLLAMA_APP") or "").strip().strip('"')
    if override and os.path.isfile(override):
        return override
    local = os.environ.get("LOCALAPPDATA") or ""
    program_files = os.environ.get("ProgramFiles") or os.environ.get("PROGRAMFILES") or ""
    roots: list[str] = []
    if local:
        roots.append(os.path.join(local, "Programs", "Ollama"))
    if program_files:
        roots.append(os.path.join(program_files, "Ollama"))
    for root in roots:
        for name in ("ollama app.exe", "ollama.exe"):
            candidate = os.path.join(root, name)
            if os.path.isfile(candidate):
                return candidate
    found = shutil.which("ollama")
    return found or None


def _ollama_launch_argv(path: str) -> list[str]:
    """Desktop app with no extra args; `ollama serve` only if the app path is missing."""
    name = os.path.basename(path).lower()
    if name == "ollama app.exe":
        return [path]
    parent = os.path.basename(os.path.dirname(os.path.abspath(path))).lower()
    if name in {"ollama.exe", "ollama"} and parent == "ollama":
        return [path]
    return [path, "serve"]


def _launch_ollama(path: str) -> None:
    """Start Ollama detached. Do not wait on the GUI."""
    argv = _ollama_launch_argv(path)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        flags = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
        flags |= int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        kwargs["creationflags"] = flags
        kwargs["close_fds"] = False
    else:
        kwargs["start_new_session"] = True
        kwargs["close_fds"] = True
    subprocess.Popen(argv, **kwargs)


def unload_ollama_model(model: str | None = None) -> str:
    """Ask Ollama to drop a loaded model from VRAM (keep_alive=0). Never raises."""
    target = (model or OLLAMA_MODEL or "").strip()
    if not target:
        return "Ollama unload skipped (no model name)"
    try:
        r = requests.post(
            f"{OLLAMA_BASE_URL}/api/generate",
            json={"model": target, "keep_alive": 0, "prompt": ""},
            timeout=30,
        )
    except requests.RequestException as e:
        return f"Ollama unload failed ({type(e).__name__})"
    if r.ok:
        return f"Ollama unloaded {target}"
    return f"Ollama unload HTTP {r.status_code} for {target}"


def ensure_ollama_running(
    *,
    wait: float | None = None,
    interval: float | None = None,
) -> tuple[bool, str]:
    """If /api/tags is down, start the desktop app and poll until it is up.

    Returns the same (ok, detail) shape as ollama_healthy(). Does not fall
    back to OpenRouter — callers do that after this returns False.
    """
    ok, detail = ollama_healthy()
    if ok:
        return ok, detail
    if "is up but model" in detail:
        return ok, detail

    wait_s = OLLAMA_START_WAIT_SEC if wait is None else max(0.0, float(wait))
    poll_s = OLLAMA_START_POLL_SEC if interval is None else max(0.0, float(interval))
    path = resolve_ollama_app()
    if path:
        _log("Starting Ollama app...")
        try:
            _launch_ollama(path)
        except OSError as e:
            _log(f"Ollama app failed to start ({type(e).__name__})")
    else:
        _log("Ollama app path not found; waiting in case the API is waking up...")

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(poll_s)
        ok, detail = ollama_healthy()
        if ok:
            _log("Ollama is up")
            return ok, detail
    _log(f"Ollama did not become reachable within {wait_s:.0f}s")
    return False, detail


def _fallback_allowed() -> bool:
    return bool(OPENROUTER_API_KEY)


def resolve_backend(*, force: bool = False) -> str:
    """Pick ollama or openrouter. Cached for the process unless force=True."""
    global _resolved_backend
    if _resolved_backend and not force:
        return _resolved_backend
    pref = configured_backend()
    if pref == "openrouter":
        if not OPENROUTER_API_KEY:
            raise LlmError(
                "LLM_BACKEND=openrouter but OPENROUTER_API_KEY isn't set. "
                "Add a key or set LLM_BACKEND=ollama."
            )
        _resolved_backend = "openrouter"
        return _resolved_backend
    ok, detail = ensure_ollama_running()
    if ok:
        _resolved_backend = "ollama"
        return _resolved_backend
    if _fallback_allowed():
        _log(f"{detail}; falling back to OpenRouter.")
        _resolved_backend = "openrouter"
        return _resolved_backend
    raise LlmError(
        f"{detail}. Start Ollama (and pull {OLLAMA_MODEL}) or set OPENROUTER_API_KEY "
        "as an optional fallback. LLM_BACKEND=ollama by default."
    )


def active_backend() -> str:
    try:
        return resolve_backend()
    except LlmError:
        return configured_backend()


def default_model() -> str:
    """Model id for the preferred backend. Does not ping Ollama (safe at import)."""
    b = _resolved_backend or configured_backend()
    if b == "openrouter":
        return OPENROUTER_MODEL
    return OLLAMA_MODEL


def model_for_backend(requested: str | None = None) -> str:
    """Map a CLI --model onto the active backend (Ollama tags vs OpenRouter ids)."""
    b = active_backend()
    req = (requested or "").strip()
    if b == "ollama":
        if req and "/" not in req:
            return req
        return OLLAMA_MODEL
    if req and "/" in req:
        return req
    return OPENROUTER_MODEL


def preflight_llm() -> str:
    """Fail fast if no usable backend. Returns a short status string."""
    backend = resolve_backend(force=True)
    if backend == "ollama":
        ok, detail = ollama_healthy()
        if not ok:
            raise LlmError(detail)
        return detail
    return f"OpenRouter fallback ({OPENROUTER_MODEL})"


def _is_rate_limited(response: requests.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code == 503:
        body = (response.text or "").lower()
        return "rate" in body or "too many" in body or "retry" in body
    try:
        data = response.json()
    except ValueError:
        return False
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        code = err.get("code")
        msg = str(err.get("message", "")).lower()
        if code == 429 or "rate" in msg or "too many" in msg:
            return True
    elif err is not None and "rate" in str(err).lower():
        return True
    return False


def _backoff_seconds(attempt: int, response: requests.Response | None = None) -> float:
    cap = 90.0
    if response is not None:
        header = response.headers.get("Retry-After")
        if header:
            try:
                return min(cap, max(1.0, float(header.strip())))
            except ValueError:
                pass
    exp = min(cap, 2.0 * (2 ** attempt))
    jitter = random.uniform(0.0, 1.0 + exp * 0.25)
    return exp + jitter


def _sleep_backoff(what: str, attempt: int, response: requests.Response | None = None) -> None:
    wait = _backoff_seconds(attempt, response)
    if response is not None:
        _log(
            f"{what}: rate-limited (HTTP {response.status_code}), "
            f"retry {attempt + 1}/{MAX_RETRIES} in {wait:.1f}s"
        )
    else:
        _log(f"{what}: request error, retry {attempt + 1}/{MAX_RETRIES} in {wait:.1f}s")
    time.sleep(wait)


def _assistant_text(message: Any) -> str:
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
            return "".join(parts).strip()
    return ""


def ollama_chat(
    system: str,
    user: str,
    *,
    model: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
    json_mode: bool = False,
    format: dict | str | None = None,
) -> str:
    url = f"{OLLAMA_BASE_URL}/api/chat"
    use_json = bool(json_mode or isinstance(format, dict))
    think = False if use_json else ollama_think_enabled(json_mode=False)
    options = ollama_generate_options(
        max_tokens=max_tokens,
        temperature=temperature,
        json_mode=use_json,
    )
    assert_fits_context(
        f"{system}\n{user}",
        int(options.get("num_ctx") or DEFAULT_OLLAMA_NUM_CTX),
        num_predict=int(options.get("num_predict") or 2800),
    )
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        # think and format are top-level /api/chat keys, never options.
        "think": think,
        "options": options,
    }
    if format is not None:
        payload["format"] = format
    elif json_mode:
        payload["format"] = "json"
    last_detail = ""
    think_retried = False
    fallback_tried = False
    for attempt in range(MAX_RETRIES + 1):
        try:
            r = requests.post(url, json=dict(payload), timeout=CHAT_TIMEOUT)
        except requests.RequestException as e:
            last_detail = type(e).__name__
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("Ollama", attempt)
            continue
        if _is_rate_limited(r):
            last_detail = f"HTTP {r.status_code}"
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("Ollama", attempt, r)
            continue
        if not r.ok:
            detail = (r.text or "")[:300]
            if (
                not fallback_tried
                and OLLAMA_FALLBACK_MODEL
                and OLLAMA_FALLBACK_MODEL != payload["model"]
                and r.status_code == 404
            ):
                _log(
                    f"model {payload['model']!r} not available; "
                    f"retrying with OLLAMA_FALLBACK_MODEL {OLLAMA_FALLBACK_MODEL}"
                )
                payload["model"] = OLLAMA_FALLBACK_MODEL
                fallback_tried = True
                continue
            raise LlmError(f"Ollama error ({r.status_code}): {detail}")
        try:
            data = r.json()
        except ValueError as e:
            raise LlmError("Ollama returned non-JSON.") from e
        if not isinstance(data, dict):
            raise LlmError("Ollama returned a non-object JSON body.")
        err = data.get("error")
        if err:
            err_s = str(err).lower()
            if (
                not fallback_tried
                and OLLAMA_FALLBACK_MODEL
                and OLLAMA_FALLBACK_MODEL != payload["model"]
                and ("not found" in err_s or "does not exist" in err_s)
            ):
                _log(
                    f"model {payload['model']!r} not available; "
                    f"retrying with OLLAMA_FALLBACK_MODEL {OLLAMA_FALLBACK_MODEL}"
                )
                payload["model"] = OLLAMA_FALLBACK_MODEL
                fallback_tried = True
                continue
            raise LlmError(f"Ollama error: {err}")
        text = _assistant_text(data.get("message"))
        if not text and payload.get("think") and not think_retried:
            _log("empty content with think=true; retrying once with think=false")
            payload["think"] = False
            think_retried = True
            continue
        if not text:
            raise LlmError("Ollama returned empty content.")
        record_llm_usage(data, model=model, backend="ollama")
        return text
    raise LlmError(
        f"Ollama still unreachable after {MAX_RETRIES + 1} attempts ({last_detail})"
    )


def openrouter_chat(
    system: str,
    user: str,
    *,
    model: str,
    max_tokens: int = 1200,
    temperature: float = 0.3,
    json_mode: bool = False,
    format: dict | str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    if not OPENROUTER_API_KEY:
        raise LlmError("OPENROUTER_API_KEY isn't set. Add it to .env.")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "X-Title": "CR_workflow",
    }
    last_detail = ""
    use_json = bool(json_mode or format is not None)
    for attempt in range(MAX_RETRIES + 1):
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if use_json or format is not None:
            payload["response_format"] = {"type": "json_object"}
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        try:
            r = requests.post(OPENROUTER_URL, headers=headers, json=payload, timeout=300)
        except requests.RequestException as e:
            last_detail = type(e).__name__
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("OpenRouter", attempt)
            continue
        if use_json and r.status_code == 400 and "response_format" in (r.text or "").lower():
            _log("OpenRouter rejected JSON response_format; retrying without it")
            use_json = False
            continue
        if _is_rate_limited(r):
            last_detail = f"HTTP {r.status_code}"
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("OpenRouter", attempt, r)
            continue
        if not r.ok:
            raise LlmError(f"OpenRouter error ({r.status_code}): {(r.text or '')[:300]}")
        data = r.json()
        if not isinstance(data, dict):
            raise LlmError("OpenRouter returned a non-object JSON body.")
        if "error" in data:
            err = data["error"]
            if isinstance(err, dict) and (
                err.get("code") == 429 or "rate" in str(err.get("message", "")).lower()
            ):
                last_detail = "error.rate_limit"
                if attempt >= MAX_RETRIES:
                    break
                _sleep_backoff("OpenRouter", attempt, r)
                continue
            raise LlmError(f"OpenRouter error: {err}")
        record_openrouter_usage(data, model=model)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmError("OpenRouter returned no choices.")
        first = choices[0] if isinstance(choices[0], dict) else {}
        text = _assistant_text(first.get("message") if isinstance(first, dict) else None)
        if not text:
            raise LlmError("OpenRouter returned empty content.")
        return text
    raise LlmRateLimitError(
        f"OpenRouter still rate-limited after {MAX_RETRIES + 1} attempts ({last_detail})"
    )


def chat(
    system: str,
    user: str,
    model: str | None = None,
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    json_mode: bool = False,
    format: dict | str | None = None,
) -> str:
    """Chat completion. Ollama by default; OpenRouter if backend says so."""
    global _resolved_backend
    backend = resolve_backend()
    use_model = model_for_backend(model)
    or_max = 1200 if max_tokens is None else max_tokens
    or_temp = 0.3 if temperature is None else temperature
    if backend == "ollama":
        try:
            return ollama_chat(
                system,
                user,
                model=use_model,
                max_tokens=max_tokens,
                temperature=temperature,
                json_mode=json_mode,
                format=format,
            )
        except LlmError as e:
            if _fallback_allowed() and "Ollama" in str(e):
                _log(f"{e}; falling back to OpenRouter.")
                _resolved_backend = "openrouter"
                return openrouter_chat(
                    system,
                    user,
                    model=model_for_backend(None),
                    max_tokens=or_max,
                    temperature=or_temp,
                    json_mode=json_mode,
                    format=format,
                )
            raise
    return openrouter_chat(
        system,
        user,
        model=use_model,
        max_tokens=or_max,
        temperature=or_temp,
        json_mode=json_mode,
        format=format,
    )
