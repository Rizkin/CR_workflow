"""Label one X-desk bullet at a time. Labelling only — no ranking or rewrite.

One Ollama /api/chat call per bullet. Never batched. Never OpenRouter.
Schema failures retry once, then emit impact 0 + parse_failed. Never crash.
Model JSON is read with json.loads only (no regex extraction).
"""

from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from llm_client import (
    CHAT_TIMEOUT,
    DEFAULT_OLLAMA_NUM_GPU,
    OLLAMA_BASE_URL,
    _assistant_text,
    _env_int,
)
from token_usage import record_llm_usage

CLASSIFY_MODEL = "qwen3.5:2b"
CLASSIFY_SEED = 7
CLASSIFY_NUM_CTX = 4096
CLASSIFY_NUM_PREDICT = 200
CLASSIFY_MAX_WORKERS = 4

TOPICS = (
    "energy",
    "rates_inflation",
    "flows",
    "equities",
    "credit",
    "geopolitics",
    "housing",
    "other",
)
ASSETS = (
    "oil",
    "gold",
    "silver",
    "ust",
    "inr",
    "usd",
    "equities",
    "credit",
    "freight",
)
TOPIC_SET = frozenset(TOPICS)
ASSET_SET = frozenset(ASSETS)

LABEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "integer"},
        "topic": {"type": "string", "enum": list(TOPICS)},
        "market_read": {"type": "boolean"},
        "assets": {
            "type": "array",
            "items": {"type": "string", "enum": list(ASSETS)},
            "minItems": 0,
            "maxItems": 3,
        },
        "impact": {"type": "integer", "minimum": 0, "maximum": 3},
        "claim": {"type": "boolean"},
    },
    "required": ["id", "topic", "market_read", "assets", "impact", "claim"],
}

# Verbatim system prompt from the user.
CLASSIFY_SYSTEM = """You label one news bullet for a macro/markets brief.
You output one JSON object. No prose. No explanation.

Fields:
id             copy the id given to you
topic          one of: energy, rates_inflation, flows, equities,
               credit, geopolitics, housing, other
market_read    true if the bullet explains or moves a price.
               false for domestic crime, protests, memorials,
               personalities, ceremonies.
assets         0 to 3 of: oil, gold, silver, ust, inr, usd,
               equities, credit, freight. Empty list if none.
impact         0 no market read
               1 background context
               2 matters this week
               3 repriced something today
claim          true if the bullet says reports, claims, alleges,
               or names a person as source without a number.
               false if it states a number or an official action.

Rules:
Use only the text in the bullet. Add no facts.
When unsure: topic other, impact 0, market_read false.
Output the JSON object and stop.

Example input:
{"id": 4, "text": "@HormuzLetter reports US diesel prices crossed
$6.00 a gallon for the first time in history."}

Example output:
{"id": 4, "topic": "energy", "market_read": true,
"assets": ["oil"], "impact": 3, "claim": false}"""

_BULLET_LINE = r"^\s*(?:[-*\u2022]|\d+[.)])\s+"
_TERMINAL_PUNCT = r"""[.!?]["'”’)\]]*\s*$"""


class ClassifyError(Exception):
    """Local Ollama / config failure for one classify request."""


@dataclass(frozen=True)
class Bullet:
    id: int
    text: str
    handle: str


@dataclass(frozen=True)
class Label:
    id: int
    topic: str
    market_read: bool
    assets: tuple[str, ...]
    impact: int
    claim: bool
    parse_failed: bool = False


def log(msg: str) -> None:
    text = str(msg)
    try:
        print(f"[tweet-classify] {text}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[tweet-classify] {fallback}", flush=True)


def assert_localhost(base_url: str | None = None) -> None:
    """Classify talks only to localhost Ollama."""
    raw = (base_url or OLLAMA_BASE_URL).strip()
    host = (urlparse(raw).hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ClassifyError(
            f"classify refuses non-localhost Ollama ({host or 'missing host'})"
        )


def default_label(bid: int) -> Label:
    return Label(
        id=bid,
        topic="other",
        market_read=False,
        assets=(),
        impact=0,
        claim=False,
        parse_failed=True,
    )


def parse_bullets(text: str) -> list[Bullet]:
    """Strip TL;DR / Tags / Entities. Drop a trailing unpunctuated bullet."""
    bullet_re = re.compile(_BULLET_LINE)
    terminal_re = re.compile(_TERMINAL_PUNCT)
    section_end = re.compile(r"^\**\s*(Tags|Entities)\s*\**\s*:", re.I)
    tldr = re.compile(r"^\**\s*TL;DR\b", re.I)
    key_points = re.compile(r"^\**\s*Key\s+points\b", re.I)
    handle_re = re.compile(r"^@([A-Za-z0-9_]+)")

    raw: list[str] = []
    collecting = False
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if not s:
            continue
        if tldr.match(s):
            continue
        if key_points.match(s):
            collecting = True
            continue
        if section_end.match(s):
            break
        if bullet_re.match(s):
            collecting = True
            raw.append(bullet_re.sub("", s).strip())
        elif collecting:
            if raw:
                raw[-1] = f"{raw[-1]} {s}"
    if raw and not terminal_re.search(raw[-1]):
        log(f"dropping trailing unpunctuated bullet: {raw[-1][:160]}")
        raw.pop()

    out: list[Bullet] = []
    for i, body in enumerate(raw, 1):
        m = handle_re.match(body)
        handle = m.group(1) if m else ""
        out.append(Bullet(id=i, text=body, handle=handle))
    return out


def user_payload(bullet: Bullet) -> str:
    return json.dumps({"id": bullet.id, "text": bullet.text}, ensure_ascii=False)


def classify_chat_payload(system: str, user: str, *, model: str = CLASSIFY_MODEL) -> dict[str, Any]:
    """Exact /api/chat body: real JSON schema, think false, fixed sampling."""
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "think": False,
        "format": LABEL_SCHEMA,
        "options": {
            "temperature": 0.0,
            "top_p": 1.0,
            "seed": CLASSIFY_SEED,
            "num_ctx": CLASSIFY_NUM_CTX,
            "num_predict": CLASSIFY_NUM_PREDICT,
            "num_gpu": max(0, _env_int("OLLAMA_NUM_GPU", DEFAULT_OLLAMA_NUM_GPU)),
        },
    }


def _ollama_label(bullet: Bullet) -> str:
    assert_localhost()
    url = f"{OLLAMA_BASE_URL.rstrip('/')}/api/chat"
    payload = classify_chat_payload(CLASSIFY_SYSTEM, user_payload(bullet))
    try:
        r = requests.post(url, json=payload, timeout=CHAT_TIMEOUT)
    except requests.RequestException as e:
        raise ClassifyError(f"Ollama request failed ({type(e).__name__})") from e
    if not r.ok:
        raise ClassifyError(f"Ollama error ({r.status_code})")
    try:
        data = r.json()
    except ValueError as e:
        raise ClassifyError("Ollama returned non-JSON") from e
    if not isinstance(data, dict):
        raise ClassifyError("Ollama returned a non-object JSON body")
    if data.get("error"):
        raise ClassifyError(f"Ollama error: {data.get('error')}")
    text = _assistant_text(data.get("message"))
    if not text:
        raise ClassifyError("Ollama returned empty content")
    record_llm_usage(data, model=payload["model"], backend="ollama")
    return text


def validate_label(obj: Any, expected_id: int) -> Label:
    if not isinstance(obj, dict):
        raise ValueError("label is not an object")
    topic = obj.get("topic")
    if topic not in TOPIC_SET:
        raise ValueError(f"bad topic {topic!r}")
    market_read = obj.get("market_read")
    if not isinstance(market_read, bool):
        raise ValueError("market_read is not a boolean")
    assets = obj.get("assets")
    if not isinstance(assets, list) or len(assets) > 3:
        raise ValueError("assets must be an array of 0-3 items")
    cleaned: list[str] = []
    for item in assets:
        if item not in ASSET_SET:
            raise ValueError(f"bad asset {item!r}")
        cleaned.append(item)
    impact = obj.get("impact")
    if isinstance(impact, bool) or not isinstance(impact, int) or impact < 0 or impact > 3:
        raise ValueError(f"bad impact {impact!r}")
    claim = obj.get("claim")
    if not isinstance(claim, bool):
        raise ValueError("claim is not a boolean")
    return Label(
        id=expected_id,
        topic=str(topic),
        market_read=market_read,
        assets=tuple(cleaned),
        impact=impact,
        claim=claim,
        parse_failed=False,
    )


def parse_label_json(raw: str, expected_id: int) -> Label:
    """json.loads only. No fence stripping, no brace-seeking."""
    obj = json.loads(raw)
    return validate_label(obj, expected_id)


def label_one(bullet: Bullet) -> Label:
    last = ""
    for attempt in range(2):
        try:
            raw = _ollama_label(bullet)
            return parse_label_json(raw, bullet.id)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            log(f"id={bullet.id} attempt {attempt + 1} failed: {last}")
    log(
        f"FAILED bullet id={bullet.id} handle=@{bullet.handle or 'unknown'} "
        f"text={bullet.text[:240]!r}"
    )
    return default_label(bullet.id)


def classify_bullets(
    bullets: list[Bullet],
    *,
    classify_one: Callable[[Bullet], Label] | None = None,
    max_workers: int = CLASSIFY_MAX_WORKERS,
) -> list[Label]:
    """One call per bullet. At most 4 in flight. Order matches input ids."""
    if not bullets:
        return []
    fn = classify_one or label_one
    workers = max(1, min(int(max_workers), CLASSIFY_MAX_WORKERS, len(bullets)))
    by_id: dict[int, Label] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(fn, b): b.id for b in bullets}
        for fut in as_completed(futs):
            bid = futs[fut]
            try:
                lab = fut.result()
            except Exception as e:
                log(f"id={bid} worker crashed: {type(e).__name__}: {e}")
                lab = default_label(bid)
            if lab.id != bid:
                lab = Label(
                    id=bid,
                    topic=lab.topic,
                    market_read=lab.market_read,
                    assets=lab.assets,
                    impact=lab.impact,
                    claim=lab.claim,
                    parse_failed=lab.parse_failed,
                )
            by_id[bid] = lab
    return [by_id.get(b.id) or default_label(b.id) for b in bullets]
