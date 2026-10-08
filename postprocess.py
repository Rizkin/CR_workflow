"""Validator, repair, and numeric/entity provenance for video summaries.

Template compliance is a code guarantee. A bullet that fails number
provenance is never emitted.
"""

from __future__ import annotations

import re
import sys
from typing import Callable

MAX_TAGS = 6
DROP_TAGS = {
    "technology",
    "business",
    "news",
    "video",
    "summary",
    "interesting",
    "finance",
}

_TLDR_LINE = re.compile(r"^\**\s*TL;DR\s*\**\s*:", re.I)
_KEY_POINTS_LINE = re.compile(r"^\**\s*Key\s+points\b", re.I)
_TAGS_LINE = re.compile(r"^\**\s*Tags\s*\**\s*:\s*(.*)$", re.I)
_ENTITIES_LINE = re.compile(r"^\**\s*Entities\s*\**\s*:\s*(.*)$", re.I)
_NOTE_LINE = re.compile(r"^\**\s*NOTE\s*\**\s*:", re.I)
_BULLET_LINE = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")
_PROMO_BULLET = re.compile(
    r"(?i)(sponsor|patreon|discord|subscribe|smash that|"
    r"link in (the )?description|brought to you|promo code|use code)"
)
_NUM_TOKEN = re.compile(r"[\d][\d,.\%]*")
_MD_BOLD = re.compile(r"\*\*")
_MD_H = re.compile(r"^#{1,6}\s+", re.M)
_PROPER_NAME = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def ungrounded_names(claim: str, source: str) -> list[str]:
    """Multi-word names in `claim` that do not appear in `source`."""
    src = _compact(source)
    missing: list[str] = []
    for name in _PROPER_NAME.findall(claim or ""):
        if _compact(name) not in src:
            missing.append(name)
    return missing


LogFn = Callable[[str], None]


def _log(msg: str, log: LogFn | None = None) -> None:
    if log:
        log(msg)
        return
    try:
        print(f"[post] {msg}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[post] {fallback}", flush=True)


def _nonempty_lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").replace("\r\n", "\n").split("\n") if ln.strip()]


def validate_summary(text: str) -> tuple[bool, list[str]]:
    """Return (ok, problems) against the FINAL_SYSTEM shape."""
    lines = _nonempty_lines(text)
    problems: list[str] = []
    if not lines:
        return False, ["empty summary"]
    if not _TLDR_LINE.match(lines[0]):
        problems.append("first non-empty line is not TL;DR:")
    if not any(_KEY_POINTS_LINE.match(ln) for ln in lines):
        problems.append("missing Key points:")
    if not any(_BULLET_LINE.match(ln) for ln in lines):
        problems.append("missing '- ' bullet")
    tag_at = next((i for i, ln in enumerate(lines) if _TAGS_LINE.match(ln)), None)
    ent_at = next((i for i, ln in enumerate(lines) if _ENTITIES_LINE.match(ln)), None)
    if tag_at is None:
        problems.append("missing Tags:")
    if ent_at is None:
        problems.append("missing Entities:")
    if tag_at is not None and ent_at is not None and ent_at < tag_at:
        problems.append("Entities: appears before Tags:")
    if ent_at is not None:
        after = lines[ent_at + 1 :]
        extra = [ln for ln in after if not _NOTE_LINE.match(ln)]
        notes = [ln for ln in after if _NOTE_LINE.match(ln)]
        if extra:
            problems.append("content after Entities: that is not a NOTE:")
        if len(notes) > 1:
            problems.append("more than one NOTE: after Entities:")
    return (len(problems) == 0), problems


def normalize_number_token(token: str) -> str:
    s = (token or "").strip()
    s = s.replace(",", "").replace("%", "").replace("$", "")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def extract_normalized_numbers(text: str) -> set[str]:
    out: set[str] = set()
    for tok in _NUM_TOKEN.findall(text or ""):
        n = normalize_number_token(tok)
        if n:
            out.add(n)
    return out


def has_repeat_loop(text: str) -> bool:
    """True if any 8-word shingle appears more than twice."""
    words = re.findall(r"\S+", text or "")
    if len(words) < 24:
        return False
    counts: dict[tuple[str, ...], int] = {}
    for i in range(len(words) - 7):
        shingle = tuple(w.lower() for w in words[i : i + 8])
        counts[shingle] = counts.get(shingle, 0) + 1
        if counts[shingle] > 2:
            return True
    return False


def _strip_markdown(text: str) -> str:
    text = _MD_BOLD.sub("", text or "")
    text = _MD_H.sub("", text)
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        stripped = line.lstrip()
        stripped = re.sub(r"^\d+[.)]\s+", "- ", stripped)
        stripped = re.sub(r"^[\t ]+", "", stripped)
        out.append(stripped)
    return "\n".join(out)


def _normalize_tag(raw: str) -> str:
    tag = raw.strip().strip("`*_").strip()
    tag = tag.lstrip("#").strip()
    tag = re.sub(r"^[\s\-\u2013\u2014]+", "", tag)
    tag = re.sub(r"[\s.,;:]+$", "", tag)
    tag = re.sub(r"\s+", "-", tag.lower())
    return re.sub(r"-{2,}", "-", tag).strip("-")


def _parse_csv_field(value: str) -> list[str]:
    return [p.strip() for p in re.split(r"[,;|]", value or "") if p.strip()]


def repair_summary(
    text: str,
    source_text: str,
    n_bullets: int,
    *,
    log: LogFn | None = None,
) -> str:
    """Force the template. Never emit a bullet that failed provenance."""
    body = _strip_markdown(text or "").strip()
    if not body:
        return (
            "TL;DR: [unclear]\n"
            "Key points:\n"
            "- [unclear]\n"
            "Tags: none\n"
            "Entities: none\n"
            "NOTE: repaired output"
        )

    lines = [ln.rstrip() for ln in body.replace("\r\n", "\n").split("\n")]
    tldr_parts: list[str] = []
    bullets: list[str] = []
    tags_raw = ""
    entities_raw = ""
    notes: list[str] = []
    mode = ""

    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        if _TLDR_LINE.match(stripped):
            rest = re.sub(r"^\**\s*TL;DR\s*\**\s*:\s*", "", stripped, flags=re.I)
            tldr_parts = [rest] if rest else []
            mode = "tldr"
            continue
        if _KEY_POINTS_LINE.match(stripped):
            mode = "bullets"
            continue
        if _TAGS_LINE.match(stripped):
            tags_raw = _TAGS_LINE.match(stripped).group(1)
            mode = ""
            continue
        if _ENTITIES_LINE.match(stripped):
            entities_raw = _ENTITIES_LINE.match(stripped).group(1)
            mode = ""
            continue
        if _NOTE_LINE.match(stripped):
            notes.append(re.sub(r"^\**\s*NOTE\s*\**\s*:\s*", "", stripped, flags=re.I))
            mode = ""
            continue
        if _BULLET_LINE.match(stripped):
            bullets.append(re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s+", "- ", stripped))
            mode = "bullets"
            continue
        if mode == "tldr":
            tldr_parts.append(stripped)
        elif mode == "bullets":
            if bullets:
                bullets[-1] = bullets[-1] + " " + stripped
            else:
                bullets.append("- " + stripped)

    kept: list[str] = []
    for b in bullets:
        if _PROMO_BULLET.search(b):
            _log(f"dropped promo bullet: {b[:120]}", log)
            continue
        missing = ungrounded_names(b, source_text)
        if missing:
            _log(f"dropped bullet with name(s) not in source {missing}: {b[:160]}", log)
            continue
        kept.append(b)
    bullets = kept

    if n_bullets > 0 and len(bullets) > n_bullets:
        bullets = bullets[:n_bullets]

    tags: list[str] = []
    seen_tags: set[str] = set()
    for raw in _parse_csv_field(tags_raw):
        tag = _normalize_tag(raw)
        if not tag or tag in DROP_TAGS or tag in seen_tags:
            continue
        seen_tags.add(tag)
        tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break

    src_lower = (source_text or "").lower()
    entities: list[str] = []
    seen_ent: set[str] = set()
    for raw in _parse_csv_field(entities_raw):
        name = raw.strip().strip("`*_").strip()
        if not name or name.lower().rstrip(".") in {"none", "n/a"}:
            continue
        if name.lower() not in src_lower:
            _log(f"dropped entity not in source: {name}", log)
            continue
        key = name.casefold()
        if key in seen_ent:
            continue
        seen_ent.add(key)
        entities.append(name)

    src_nums = extract_normalized_numbers(source_text)
    provenanced: list[str] = []
    for b in bullets:
        bad = False
        for tok in _NUM_TOKEN.findall(b):
            n = normalize_number_token(tok)
            if n and n not in src_nums:
                _log(f"dropped bullet failing number provenance ({tok}): {b[:160]}", log)
                bad = True
                break
        if not bad:
            provenanced.append(b)
    bullets = provenanced

    tldr_raw = " ".join(p for p in tldr_parts if p).strip()
    tldr_sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", tldr_raw) if s.strip()]
    grounded_tldr = [s for s in tldr_sentences if not ungrounded_names(s, source_text)]
    for s in tldr_sentences:
        missing = ungrounded_names(s, source_text)
        if missing:
            _log(f"dropped TL;DR sentence with name(s) not in source {missing}: {s[:160]}", log)
    tldr = " ".join(grounded_tldr).strip() or "[unclear]"
    if not bullets:
        bullets = ["- [unclear]"]
    tag_line = ", ".join(tags) if tags else "none"
    ent_line = ", ".join(entities) if entities else "none"

    out = [
        f"TL;DR: {tldr}",
        "Key points:",
        *bullets,
        f"Tags: {tag_line}",
        f"Entities: {ent_line}",
    ]
    if notes:
        out.append(f"NOTE: {notes[0]}")
    return "\n".join(out)


def apply_summary_guard(
    body: str,
    source_text: str,
    n_bullets: int,
    *,
    retry_fn: Callable[[], str] | None = None,
    log: LogFn | None = None,
) -> str:
    """Validate; one retry; then repair. Always drop provenance failures."""
    ok, problems = validate_summary(body)
    looped = has_repeat_loop(body)
    if (not ok or looped) and retry_fn is not None:
        if looped:
            _log("loop detector fired; retrying once", log)
        else:
            _log("validation failed (" + "; ".join(problems) + "); retrying once", log)
        try:
            body = retry_fn() or body
        except Exception as e:
            _log(f"retry failed: {type(e).__name__}", log)
        ok, problems = validate_summary(body)
        looped = has_repeat_loop(body)
    repaired = repair_summary(body, source_text, n_bullets, log=log)
    still_bad = (not ok) or looped or (not validate_summary(repaired)[0])
    if still_bad:
        if "NOTE:" not in repaired:
            repaired = repaired.rstrip() + "\nNOTE: repaired output"
        elif "repaired output" not in repaired.lower():
            repaired = repaired.rstrip() + "\nNOTE: repaired output"
    return repaired
