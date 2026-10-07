"""Deterministic X-desk brief + review queue. No LLM.

Joins classify labels to the ORIGINAL bullet text by id. Drops noise,
dedupes, prefixes unverified claims, and routes quoted sentences to review.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from tweet_postprocess.classify import (
    Bullet,
    Label,
    classify_bullets,
    parse_bullets,
)

EMPTY_BLUF = "No high-signal items parsed from today's digest."
EMPTY_WATCH = "No dated catalysts cited in today's source notes."

_QUOTED = re.compile(r'["“]([^"”]+)["”]')
_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
)
_MONTH_DAY = re.compile(rf"\b({_MONTH}\s+\d{{1,2}}(?:,\s*\d{{4}})?)\b", re.I)
_MONTH_EVENT = re.compile(
    rf"\b({_MONTH}\s+(?:Fed\s+)?(?:rate\s+hike|rate\s+cut|FOMC|meeting|"
    rf"vote|decision|release|print))\b",
    re.I,
)
_TWEETS_STEM = re.compile(r"^(\d{8})_tweets$", re.I)
_YMD = re.compile(r"(\d{8})")


@dataclass(frozen=True)
class Assembled:
    id: int
    text: str
    handle: str
    topic: str
    assets: tuple[str, ...]
    impact: int
    claim: bool
    market_read: bool
    parse_failed: bool
    quoted: bool


def log(msg: str) -> None:
    try:
        print(f"[tweet-assemble] {msg}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = str(msg).encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[tweet-assemble] {fallback}", flush=True)


def date_iso_from_tweets_path(path: Path) -> str:
    m = _TWEETS_STEM.match(path.stem) or _YMD.search(path.name)
    raw = m.group(1) if m else ""
    if not raw:
        return ""
    try:
        return datetime.strptime(raw, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def output_paths(tweets_path: Path, *, output_dir: Path | None = None) -> tuple[Path, Path]:
    tweets_path = Path(tweets_path)
    dest = Path(output_dir) if output_dir is not None else tweets_path.parent
    if tweets_path.name.endswith("_tweets.md"):
        stem = tweets_path.name[: -len("_tweets.md")]
    else:
        stem = tweets_path.stem
    return dest / f"{stem}_brief.md", dest / f"{stem}_review.md"


def has_quoted_sentence(text: str) -> bool:
    """True when the bullet contains a quoted sentence (not a short phrase)."""
    for m in _QUOTED.finditer(text or ""):
        inner = m.group(1).strip()
        if len(inner.split()) < 2:
            continue
        if inner[:1].isupper() or re.search(r"[.!?]", inner):
            return True
    return False


def apply_claim_prefix(text: str, handle: str, claim: bool) -> str:
    if not claim or not handle:
        return text
    prefix = f"@{handle}"
    body = (text or "").lstrip()
    if body.lower().startswith(prefix.lower()):
        return text
    return f"{prefix} {body}"


def extract_watch_ahead(texts: list[str]) -> list[str]:
    """Dated catalysts already present in remaining bullets. Never invent."""
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for pat in (_ISO_DATE, _MONTH_DAY, _MONTH_EVENT):
            for m in pat.finditer(text or ""):
                phrase = " ".join(m.group(0).split())
                key = phrase.lower()
                if key in seen:
                    continue
                seen.add(key)
                found.append(phrase)
    return found


def _join(bullets: list[Bullet], labels: list[Label]) -> list[Assembled]:
    by_id = {b.id: b for b in bullets}
    rows: list[Assembled] = []
    for lab in labels:
        src = by_id.get(lab.id)
        if src is None:
            log(f"label id={lab.id} has no original bullet; skipped")
            continue
        rows.append(
            Assembled(
                id=src.id,
                text=src.text,
                handle=src.handle,
                topic=lab.topic,
                assets=lab.assets,
                impact=lab.impact,
                claim=lab.claim,
                market_read=lab.market_read,
                parse_failed=lab.parse_failed,
                quoted=has_quoted_sentence(src.text),
            )
        )
    return rows


def _dedupe(rows: list[Assembled]) -> list[Assembled]:
    """Keep highest impact per (handle, frozenset(assets)). Input must be sorted."""
    seen: set[tuple[str, frozenset[str]]] = set()
    out: list[Assembled] = []
    for row in rows:
        key = (row.handle.lower(), frozenset(row.assets))
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def render_brief(date_iso: str, bluf: list[str], watch: list[str]) -> str:
    """Match brief_core headings: Bottom line up front, then Watch ahead / catalysts."""
    title_date = date_iso or "undated"
    parts = [
        "---",
        f'title: "Analyst Brief — {title_date}"',
        f"date: {title_date}",
        "type: daily-brief",
        "tags: [daily-brief, x-desk]",
        'sources: ["X desk"]',
        "---",
        "",
        f"# Analyst Brief — {title_date}",
        "",
        "## Bottom line up front",
    ]
    if bluf:
        parts.extend(f"- {line}" for line in bluf)
    else:
        parts.append(f"- {EMPTY_BLUF}")
    parts.append("")
    parts.append("## Watch ahead / catalysts")
    if watch:
        parts.extend(f"- {line}" for line in watch)
    else:
        parts.append(f"- {EMPTY_WATCH}")
    parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def render_review(date_iso: str, quoted: list[str], failed: list[str]) -> str:
    title_date = date_iso or "undated"
    parts = [f"# Review queue — {title_date}", ""]
    if not quoted and not failed:
        parts.append("Nothing queued for review.")
        parts.append("")
        return "\n".join(parts).rstrip() + "\n"
    if quoted:
        parts.append("## Quoted sentences")
        parts.extend(f"- {line}" for line in quoted)
        parts.append("")
    if failed:
        parts.append("## Classify failures")
        parts.extend(f"- {line}" for line in failed)
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def assemble_brief(
    bullets: list[Bullet],
    labels: list[Label],
    *,
    date_iso: str,
) -> tuple[str, str]:
    """Return (brief_markdown, review_markdown). Deterministic. No LLM."""
    rows = _join(bullets, labels)
    quoted_lines: list[str] = []
    failed_lines: list[str] = []
    kept: list[Assembled] = []
    for row in rows:
        if row.quoted:
            quoted_lines.append(row.text)
            continue
        if row.parse_failed:
            failed_lines.append(
                f"id={row.id} @{row.handle or 'unknown'} {row.text}"
            )
            continue
        if row.impact <= 0 or not row.market_read:
            continue
        kept.append(row)

    kept.sort(key=lambda r: (-r.impact, r.topic, r.id))
    kept = _dedupe(kept)
    bluf = [apply_claim_prefix(r.text, r.handle, r.claim) for r in kept]
    watch = extract_watch_ahead([r.text for r in kept])
    return render_brief(date_iso, bluf, watch), render_review(
        date_iso, quoted_lines, failed_lines
    )


def process_tweets_file(
    path: Path,
    *,
    classify_fn=None,
    output_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Parse → classify (or inject) → assemble → write brief + review."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    bullets = parse_bullets(text)
    log(f"parsed {len(bullets)} bullet(s) from {path.name}")
    if classify_fn is not None:
        labels = classify_fn(bullets)
    else:
        labels = classify_bullets(bullets)
    date_iso = date_iso_from_tweets_path(path)
    brief_md, review_md = assemble_brief(bullets, labels, date_iso=date_iso)
    brief_path, review_path = output_paths(path, output_dir=output_dir)
    brief_path.parent.mkdir(parents=True, exist_ok=True)
    brief_path.write_text(brief_md, encoding="utf-8", newline="\n")
    review_path.write_text(review_md, encoding="utf-8", newline="\n")
    return brief_path, review_path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Classify X desk tweets.md and assemble a BLUF brief + review queue.",
    )
    p.add_argument("tweets", type=Path, help="Path to YYYYMMDD_tweets.md")
    p.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for *_brief.md and *_review.md (default: next to the tweets file).",
    )
    args = p.parse_args(argv)
    tweets = args.tweets.expanduser()
    if not tweets.is_file():
        print(f"File not found: {tweets}", file=sys.stderr)
        return 1
    brief, review = process_tweets_file(tweets, output_dir=args.output_dir)
    print(f"Wrote {brief}")
    print(f"Wrote {review}")
    return 0
