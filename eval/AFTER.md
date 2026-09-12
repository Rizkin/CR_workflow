# AFTER

Live Ollama `qwen3.5:2b` on four synthetic fixtures (no YouTube). Long interview
and 30-minute fixture were not re-summarized live. Saved compare-park rows are
the same pre-pack files as BASELINE and are listed only for continuity.

## Live fixtures only (the comparison that matters)

- template pass rate: 1.000
- number recall: 0.730
- number precision: 1.000
- ad leakage (mean hits): 0.000
- entity precision: 1.000
- mean wall-clock seconds: 4.43

Limitations: no live run of `midlength_30min` or `long_umayyad` (too long for
this pass). SponsorBlock timed out on the synthetic sponsor id, so that fixture
used regex-only ad removal.

## Combined rows (live + saved long_umayyad)

Live Ollama: yes
Rows scored: 8

- template pass rate: 0.625
- number recall: 0.365
- number precision: 1.000
- ad leakage (mean hits): 0.000
- entity precision: 0.963
- mean wall-clock seconds: 2.22

## Per row

- `short_clip`: template=1 recall=1.00 prec=1.00 ads=0 ent=1.00 sec=10.1
- `sponsor_midroll`: template=1 recall=0.25 prec=1.00 ads=0 ent=1.00 sec=2.3
- `truncated`: template=1 recall=0.67 prec=1.00 ads=0 ent=1.00 sec=3.0
- `non_english`: template=1 recall=1.00 prec=1.00 ads=0 ent=1.00 sec=2.3
- `long_umayyad:20260912_Why_the_Umayyads_Poisoned_Their_Own_Caliph_mX8U8HO_HK0.singlepass.md`: template=0 recall=0.00 prec=1.00 ads=0 ent=1.00 sec=0.0
- `long_umayyad:20260912_Why_the_Umayyads_Poisoned_Their_Own_Caliph_mX8U8HO_HK0.qwen2b.singlepass.md`: template=0 recall=0.00 prec=1.00 ads=0 ent=1.00 sec=0.0
- `long_umayyad:mX8U8HO_HK0.qwen3.5-2b.ctx16384.gpu99.md`: template=1 recall=0.00 prec=1.00 ads=0 ent=0.70 sec=0.0
- `long_umayyad:mX8U8HO_HK0.qwen3.5-2b.ctx24576.gpu99.md`: template=0 recall=0.00 prec=1.00 ads=0 ent=1.00 sec=0.0
