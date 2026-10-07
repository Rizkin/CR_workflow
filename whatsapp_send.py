"""Blueticks WhatsApp delivery for the analyst brief.

Official REST API only (https://api.blueticks.co). Missing
BLUETICKS_API_KEY or BLUETICKS_TO: skip send. API errors are logged
and must not fail the daily job. Transient document send failures
retry up to three more times (10-minute gap by default).

If BLUETICKS_TO_OVERRIDE and BLUETICKS_TO_OVERRIDE_DATE are set, the
recipient is the override only when today's IST calendar date (the
morning the 7:00 a.m. job runs) equals OVERRIDE_DATE; otherwise
BLUETICKS_TO. That clock is IST *now*, not the content day (yesterday).
"""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import dotenv_values

from error_log import append_runtime_error, redact
from token_usage import ist_now, parse_iso_date

BLUETICKS_BASE = "https://api.blueticks.co"
WHATSAPP_TEXT_LIMIT = 3500
WHATSAPP_MAX_ATTEMPTS = 4
WHATSAPP_RETRY_DELAY_SEC_DEFAULT = 600
_ENV_PATH = Path(__file__).resolve().parent / ".env"
_TO_ENV_KEYS = (
    "BLUETICKS_TO",
    "BLUETICKS_TO_OVERRIDE",
    "BLUETICKS_TO_OVERRIDE_DATE",
)

SKIPPED = "skipped"
SENT = "sent"
SENT_TEXT = "sent_text"
FAILED = "failed"


def configured() -> bool:
    key, to = _creds()
    return bool(key and to)


def missing_recipient() -> bool:
    """True when the API key is set but BLUETICKS_TO is empty."""
    key, to = _creds()
    return bool(key) and not bool(to)


def send_brief_document(
    path: Path,
    caption: str,
    *,
    sleep: Callable[[float], None] | None = None,
) -> str:
    """Send the brief as a Blueticks document. Best-effort.

    Returns SKIPPED (no env), SENT (document), SENT_TEXT (truncated body
    fallback after a 4xx media response), or FAILED. Never raises to the
    caller.

    Transient document failures retry up to three more times with
    WHATSAPP_RETRY_DELAY_SEC (default 600) between attempts. `sleep` is
    that wait (tests inject a mock; production uses time.sleep).
    """
    if not configured():
        return SKIPPED
    path = Path(path)
    if not path.is_file():
        _fail(f"WhatsApp document skipped; file not found: {path.name}")
        return FAILED
    cap = (caption or "").strip() or path.name
    try:
        if _send_document_with_retries(path, cap, sleep=sleep):
            return SENT
        _fail(f"WhatsApp document send failed for {path.name} to={masked_to()}")
        return FAILED
    except _Http4xx:
        pass
    except Exception as e:
        _fail(f"WhatsApp document send failed: {type(e).__name__}: {e}")
        return FAILED
    try:
        body = _brief_text_for_fallback(path)
        if _send_text_message(_truncate_brief_text(body, path.name)):
            return SENT_TEXT
    except Exception as e:
        _fail(f"WhatsApp text fallback failed: {type(e).__name__}: {e}")
        return FAILED
    _fail(f"WhatsApp send failed for {path.name} to={masked_to()}")
    return FAILED


def send_text(text: str) -> str:
    """Session text message (failure pings). Best-effort. Never raises."""
    if not configured():
        return SKIPPED
    body = (text or "").strip()
    if not body:
        return FAILED
    try:
        if _send_text_message(_truncate_brief_text(body, "message")):
            return SENT
    except Exception as e:
        _fail(f"WhatsApp text send failed: {type(e).__name__}: {e}")
        return FAILED
    _fail(f"WhatsApp text send failed to={masked_to()}")
    return FAILED


def apply_dotenv_recipient_vars(env_path: Path | None = None) -> None:
    """Make `.env` win for recipient vars (empty values clear leftovers).

    python-dotenv does not override existing process env by default, so a
    one-day PowerShell `BLUETICKS_TO_OVERRIDE=...` can pin a leftover
    recipient after OVERRIDE_DATE has passed. Call this after `load_dotenv`.
    """
    path = Path(env_path) if env_path is not None else _ENV_PATH
    if not path.is_file():
        return
    vals = dotenv_values(path)
    for key in _TO_ENV_KEYS:
        if key not in vals:
            continue
        raw = vals[key]
        os.environ[key] = "" if raw is None else str(raw).strip()


def _creds(when: datetime | None = None) -> tuple[str, str]:
    key = (os.getenv("BLUETICKS_API_KEY") or "").strip()
    return key, _resolve_to(when)


def _resolve_to(when: datetime | None = None) -> str:
    """Default BLUETICKS_TO, or OVERRIDE when the IST run-morning date matches.

    `when` is the clock (defaults to now). It is converted to Asia/Kolkata
    and compared as a calendar date. Do not pass the content day (the
    previous IST date the 7:00 a.m. job covers) — that is an off-by-one
    versus OVERRIDE_DATE.
    """
    default = _normalize_to(os.getenv("BLUETICKS_TO") or "")
    override = _normalize_to(os.getenv("BLUETICKS_TO_OVERRIDE") or "")
    raw_date = (os.getenv("BLUETICKS_TO_OVERRIDE_DATE") or "").strip()
    if not override or not raw_date:
        return default
    try:
        override_day = parse_iso_date(raw_date)
    except ValueError:
        return default
    if ist_now(when).date() == override_day:
        return override
    return default


def _last4(to: str) -> str:
    s = (to or "").strip()
    if len(s) < 4:
        return "????"
    return s[-4:]


def masked_to(when: datetime | None = None) -> str:
    """Last four characters of the resolved E.164, or `unset`."""
    to = _resolve_to(when)
    if not to:
        return "unset"
    return f"...{_last4(to)}"


def _log_dest(action: str, to: str) -> None:
    print(f"[whatsapp] {action} to={_mask(to)}", flush=True)


def _mask(to: str) -> str:
    if not to:
        return "unset"
    return f"...{_last4(to)}"


def _normalize_to(raw: str) -> str:
    s = (raw or "").strip().replace(" ", "").replace("-", "")
    if not s:
        return ""
    if not s.startswith("+"):
        s = "+" + s
    return s


def _scheduled_url(to: str) -> str:
    return f"{BLUETICKS_BASE}/v1/scheduled-messages/{quote(to, safe='')}"


def _auth_headers(key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


_TEXT_SUFFIXES = {".md", ".txt"}


def _brief_text_for_fallback(path: Path) -> str:
    """Plain text for the 4xx fallback. Never dump a .docx zip as UTF-8."""
    path = Path(path)
    if path.suffix.lower() in _TEXT_SUFFIXES:
        return path.read_text(encoding="utf-8", errors="replace")
    sibling = path.with_suffix(".md")
    if sibling.is_file() and sibling.resolve() != path.resolve():
        return sibling.read_text(encoding="utf-8", errors="replace")
    return f"[full file on disk: {path.name}]"


def _truncate_brief_text(body: str, filename: str) -> str:
    text = body or ""
    if len(text) <= WHATSAPP_TEXT_LIMIT:
        return text
    note = f"\n\n[truncated — full file on disk: {filename}]"
    keep = WHATSAPP_TEXT_LIMIT - len(note)
    if keep < 1:
        return note[:WHATSAPP_TEXT_LIMIT]
    return text[:keep].rstrip() + note


def _retry_delay_sec() -> float:
    raw = (os.getenv("WHATSAPP_RETRY_DELAY_SEC") or "").strip()
    if not raw:
        return float(WHATSAPP_RETRY_DELAY_SEC_DEFAULT)
    try:
        val = float(raw)
    except ValueError:
        return float(WHATSAPP_RETRY_DELAY_SEC_DEFAULT)
    if val < 0:
        return float(WHATSAPP_RETRY_DELAY_SEC_DEFAULT)
    return val


def _delay_log(seconds: float) -> str:
    if seconds == int(seconds):
        return str(int(seconds))
    return str(seconds)


def _send_document_with_retries(
    path: Path,
    caption: str,
    *,
    sleep: Callable[[float], None] | None = None,
) -> bool:
    """POST the document up to WHATSAPP_MAX_ATTEMPTS times on transients.

    Attempt 1 is the original send. On timeout, 5xx, connection errors,
    or Blueticks success:false / disconnected engine, wait
    WHATSAPP_RETRY_DELAY_SEC and try again (max 3 waits). Stop on the
    first success. 4xx is not retried (raised as _Http4xx).
    """
    sleeper = time.sleep if sleep is None else sleep
    delay = _retry_delay_sec()
    last_detail = ""
    for attempt in range(1, WHATSAPP_MAX_ATTEMPTS + 1):
        try:
            if _send_document(path, caption):
                return True
            last_detail = "document send returned false"
        except _Http4xx:
            raise
        except _TransientFailure as e:
            last_detail = str(e) or type(e).__name__
        except (requests.Timeout, requests.ConnectionError) as e:
            last_detail = redact(f"{type(e).__name__}: {e}")
        except requests.exceptions.RequestException as e:
            last_detail = redact(f"{type(e).__name__}: {e}")
        if attempt >= WHATSAPP_MAX_ATTEMPTS:
            break
        print(
            f"[whatsapp] send failed (attempt {attempt}/{WHATSAPP_MAX_ATTEMPTS}) "
            f"{last_detail}; retrying in {_delay_log(delay)}s",
            flush=True,
        )
        sleeper(delay)
    return False


def _send_document(path: Path, caption: str) -> bool:
    key, to = _creds()
    _log_dest("sending document", to)
    payload = {
        "type": "media",
        "mediaKind": "document",
        "mediaFilename": path.name,
        "text": caption,
        "mediaBase64": base64.b64encode(path.read_bytes()).decode("ascii"),
    }
    r = requests.post(
        _scheduled_url(to),
        headers=_auth_headers(key),
        json=payload,
        timeout=60,
    )
    data = _json(r)
    if _is_success(r, data):
        return True
    detail = _error_detail(r, data)
    if 400 <= r.status_code < 500:
        raise _Http4xx(detail)
    raise _TransientFailure(detail)


def _send_text_message(body: str) -> bool:
    key, to = _creds()
    _log_dest("sending text", to)
    payload = {"type": "text", "text": (body or "")[:WHATSAPP_TEXT_LIMIT]}
    r = requests.post(
        _scheduled_url(to),
        headers=_auth_headers(key),
        json=payload,
        timeout=30,
    )
    data = _json(r)
    return _is_success(r, data)


def _is_success(r: requests.Response, data: dict) -> bool:
    if not r.ok:
        return False
    if isinstance(data, dict) and data.get("success") is False:
        return False
    return True


def _json(r: requests.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_detail(r: requests.Response, data: dict) -> str:
    msg = ""
    if isinstance(data, dict):
        err = data.get("error") or data.get("message") or ""
        if isinstance(err, dict):
            msg = err.get("message") or err.get("error") or ""
        else:
            msg = str(err)
    snippet = f"HTTP {r.status_code} {msg}".strip()
    if snippet == f"HTTP {r.status_code}":
        snippet = f"HTTP {r.status_code} {(r.text or '')[:200]}"
    return redact(snippet)


def _fail(detail: str) -> None:
    append_runtime_error("whatsapp_send", detail)


class _Http4xx(RuntimeError):
    """Media POST returned 4xx — caller may fall back to text."""


class _TransientFailure(RuntimeError):
    """Retryable document send failure (timeout, 5xx, engine down)."""
