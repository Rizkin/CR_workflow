"""X desk postprocess: per-bullet classify, then deterministic assemble."""

from tweet_postprocess.assemble import (
    apply_claim_prefix,
    assemble_brief,
    date_iso_from_tweets_path,
    extract_watch_ahead,
    has_quoted_sentence,
    main,
    output_paths,
    process_tweets_file,
    render_brief,
    render_review,
)
from tweet_postprocess.classify import (
    CLASSIFY_SYSTEM,
    LABEL_SCHEMA,
    Bullet,
    Label,
    classify_bullets,
    parse_bullets,
)

__all__ = [
    "CLASSIFY_SYSTEM",
    "LABEL_SCHEMA",
    "Bullet",
    "Label",
    "apply_claim_prefix",
    "assemble_brief",
    "classify_bullets",
    "date_iso_from_tweets_path",
    "extract_watch_ahead",
    "has_quoted_sentence",
    "main",
    "output_paths",
    "parse_bullets",
    "process_tweets_file",
    "render_brief",
    "render_review",
]
