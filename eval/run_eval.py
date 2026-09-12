"""Score summarizer outputs against hand-written expected fixtures.

Six metrics (Step 0 / Step 8 of the qwen3.5:2b hardening pack):
  template pass, number recall, number precision, ad leakage,
  entity precision, mean wall-clock seconds.

Offline mode scores already-saved summaries. Live mode calls summarize()
for a subset of fixtures when Ollama is reachable.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
EXPECTED = Path(__file__).resolve().parent / "expected"
COMPARE_PARK = ROOT / "_compare_park"

# Saved compare-park summaries used when there is no live Ollama run.
SAVED_SUMMARIES = {
    "long_umayyad": [
        COMPARE_PARK / "20260912_Why_the_Umayyads_Poisoned_Their_Own_Caliph_mX8U8HO_HK0.singlepass.md",
        COMPARE_PARK / "20260912_Why_the_Umayyads_Poisoned_Their_Own_Caliph_mX8U8HO_HK0.qwen2b.singlepass.md",
        COMPARE_PARK / "mX8U8HO_HK0.qwen3.5-2b.ctx16384.gpu99.md",
        COMPARE_PARK / "mX8U8HO_HK0.qwen3.5-2b.ctx24576.gpu99.md",
    ]
}

FIXTURE_IDS = (
    "short_clip",
    "sponsor_midroll",
    "truncated",
    "non_english",
    "midlength_30min",
    "long_umayyad",
)

# Live subset: skip the long interview unless --all-live.
DEFAULT_LIVE_IDS = (
    "short_clip",
    "sponsor_midroll",
    "truncated",
    "non_english",
)


def _simple_yaml_list(text: str, key: str) -> list[str]:
    """Parse a one-key list from a tiny YAML subset. No invented values."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_key = False
    for raw in lines:
        line = raw.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue
        if line.startswith(f"{key}:"):
            in_key = True
            rest = line.split(":", 1)[1].strip()
            if rest:
                out.append(rest.strip("\"'"))
            continue
        if in_key:
            if line.startswith(" ") or line.startswith("-"):
                item = line.strip()
                if item.startswith("- "):
                    item = item[2:].strip().strip("\"'")
                    if item:
                        out.append(item)
                continue
            in_key = False
    return out


def load_expected(fid: str) -> dict[str, list[str]]:
    path = EXPECTED / f"{fid}.yaml"
    raw = path.read_text(encoding="utf-8")
    return {
        "must_contain_numbers": _simple_yaml_list(raw, "must_contain_numbers"),
        "must_not_contain": _simple_yaml_list(raw, "must_not_contain"),
        "expected_entities": _simple_yaml_list(raw, "expected_entities"),
    }


def load_fixture(fid: str) -> str:
    return (FIXTURES / f"{fid}.txt").read_text(encoding="utf-8")


def _norm_number(token: str) -> str:
    s = token.strip().strip("$,%")
    s = s.replace(",", "")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def numeric_tokens(text: str) -> list[str]:
    import re

    return re.findall(r"[\d][\d,.\%]*", text or "")


def number_precision(output: str, source: str) -> float:
    out_nums = [_norm_number(t) for t in numeric_tokens(output) if _norm_number(t)]
    src_set = {_norm_number(t) for t in numeric_tokens(source) if _norm_number(t)}
    if not out_nums:
        return 1.0
    hits = sum(1 for n in out_nums if n in src_set)
    return hits / len(out_nums)


def number_recall(output: str, must: list[str]) -> float:
    if not must:
        return 1.0
    blob = output or ""
    norms = {_norm_number(t) for t in numeric_tokens(blob)}
    hits = 0
    for item in must:
        want = _norm_number(item)
        if want and (want in norms or item in blob):
            hits += 1
    return hits / len(must)


def ad_leakage(output: str, banned: list[str]) -> int:
    low = (output or "").lower()
    return sum(1 for b in banned if b.lower() in low)


def entity_precision(output: str, source: str) -> float:
    import re

    m = re.search(r"(?im)^\**\s*Entities\s*\**\s*:\s*(.*)$", output or "")
    if not m:
        return 1.0
    value = m.group(1).strip()
    if not value or value.lower().rstrip(".") in {"none", "n/a"}:
        return 1.0
    names = [p.strip() for p in value.split(",") if p.strip()]
    if not names:
        return 1.0
    src = (source or "").lower()
    hits = sum(1 for n in names if n.lower() in src)
    return hits / len(names)


def template_pass(output: str) -> bool:
    from postprocess import validate_summary

    ok, _ = validate_summary(output)
    return ok


def strip_saved_header(text: str) -> str:
    from yt_summarize import extract_tldr_key_points

    return extract_tldr_key_points(text)


def score_pair(output: str, source: str, expected: dict[str, list[str]], *, seconds: float = 0.0) -> dict:
    return {
        "template_pass": 1.0 if template_pass(output) else 0.0,
        "number_recall": number_recall(output, expected["must_contain_numbers"]),
        "number_precision": number_precision(output, source),
        "ad_leakage": float(ad_leakage(output, expected["must_not_contain"])),
        "entity_precision": entity_precision(output, source),
        "seconds": float(seconds),
    }


def mean_metrics(rows: list[dict]) -> dict[str, float]:
    if not rows:
        return {
            "template_pass": 0.0,
            "number_recall": 0.0,
            "number_precision": 0.0,
            "ad_leakage": 0.0,
            "entity_precision": 0.0,
            "seconds": 0.0,
        }
    keys = ("template_pass", "number_recall", "number_precision", "ad_leakage", "entity_precision", "seconds")
    return {k: sum(r[k] for r in rows) / len(rows) for k in keys}


def ollama_up() -> bool:
    try:
        from llm_client import ollama_healthy

        ok, _ = ollama_healthy()
        return ok
    except Exception:
        return False


def run_live(fid: str, source: str) -> tuple[str, float]:
    from transcript_filter import filter_transcript
    from yt_summarize import summarize, finalize_summary

    cleaned = filter_transcript(source, video_id=fid, cues=None)
    t0 = time.perf_counter()
    raw = summarize(cleaned, fid, "eval", None)
    body = finalize_summary(raw, cleaned, origin=fid)
    return body, time.perf_counter() - t0


def collect_offline_rows() -> list[tuple[str, dict, str]]:
    """Score saved compare-park summaries plus any fixture that has no LLM output."""
    rows: list[tuple[str, dict, str]] = []
    for fid, paths in SAVED_SUMMARIES.items():
        source = load_fixture(fid)
        expected = load_expected(fid)
        for path in paths:
            if not path.is_file():
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
            body = strip_saved_header(raw)
            rows.append((f"{fid}:{path.name}", score_pair(body, source, expected), body))
    return rows


def format_report(title: str, rows: list[tuple[str, dict, str]], *, live: bool, note: str) -> str:
    means = mean_metrics([r[1] for r in rows])
    lines = [
        f"# {title}",
        "",
        note,
        "",
        f"Live Ollama: {'yes' if live else 'no'}",
        f"Rows scored: {len(rows)}",
        "",
        "## Six metrics (mean across scored rows)",
        "",
        f"- template pass rate: {means['template_pass']:.3f}",
        f"- number recall: {means['number_recall']:.3f}",
        f"- number precision: {means['number_precision']:.3f}",
        f"- ad leakage (mean hits): {means['ad_leakage']:.3f}",
        f"- entity precision: {means['entity_precision']:.3f}",
        f"- mean wall-clock seconds: {means['seconds']:.2f}",
        "",
        "## Per row",
        "",
    ]
    for name, m, _body in rows:
        lines.append(
            f"- `{name}`: template={m['template_pass']:.0f} "
            f"recall={m['number_recall']:.2f} prec={m['number_precision']:.2f} "
            f"ads={m['ad_leakage']:.0f} ent={m['entity_precision']:.2f} "
            f"sec={m['seconds']:.1f}"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Hardening-pack eval harness.")
    p.add_argument("--live", action="store_true", help="Call summarize() when Ollama is up.")
    p.add_argument("--all-live", action="store_true", help="Include the long interview in a live run.")
    p.add_argument("--out", type=Path, default=None, help="Write markdown report here.")
    p.add_argument("--title", default="Eval report")
    args = p.parse_args(argv)

    live_ok = ollama_up()
    rows: list[tuple[str, dict, str]] = []
    note = ""
    used_live = False

    if args.live and live_ok:
        used_live = True
        ids = FIXTURE_IDS if args.all_live else DEFAULT_LIVE_IDS
        note = (
            f"Live subset: {', '.join(ids)}. "
            "Long interview skipped unless --all-live."
            if not args.all_live
            else f"Live run over {', '.join(ids)}."
        )
        for fid in ids:
            source = load_fixture(fid)
            expected = load_expected(fid)
            try:
                body, sec = run_live(fid, source)
                rows.append((fid, score_pair(body, source, expected, seconds=sec), body))
            except Exception as e:
                rows.append(
                    (
                        fid,
                        {
                            "template_pass": 0.0,
                            "number_recall": 0.0,
                            "number_precision": 0.0,
                            "ad_leakage": 0.0,
                            "entity_precision": 0.0,
                            "seconds": 0.0,
                        },
                        f"ERROR: {type(e).__name__}: {e}",
                    )
                )
        offline = collect_offline_rows()
        if offline:
            note += " Also scored saved compare-park summaries for long_umayyad."
            rows.extend(offline)
    else:
        note = (
            "no live run"
            if not live_ok
            else "no live run (pass --live to call Ollama)"
        )
        note += ". Metrics computed from already-saved summaries where possible."
        rows = collect_offline_rows()

    report = format_report(args.title, rows, live=used_live, note=note)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
