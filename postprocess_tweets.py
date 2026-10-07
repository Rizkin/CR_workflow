#!/usr/bin/env python3
"""CLI: python -m postprocess_tweets path/to/YYYYMMDD_tweets.md"""

from tweet_postprocess.assemble import main

if __name__ == "__main__":
    raise SystemExit(main())
