# Optional small-pool snippet deferral

Set `AUTOFIND_DEFER_SMALL_SNIPPETS=1` before searching to defer chunk-text
decoding for ordinary ranked pools smaller than 100 candidates. Default is off.

## Hypothesis and baseline

`search_page` already defers snippets for large candidate pools, but eagerly
hydrated chunk text for every lexical/semantic candidate when the combined pool
was below 100. A single-term query typically has 50 BM25 candidates while the
page shows 12 (fewer after grouping), so most decoded text was discarded. With
`AUTOFIND_FAST_NAME_SLICE=1` enabled in both arms on the 20,000-file synthetic
corpus, the 46-query probe set had a median-of-medians latency of 2.40 ms,
mean 2.80 ms and p90 3.49 ms.

## Change

When the option is enabled, small ordinary pools use the existing deferred
snippet path: `_rank` hydrates only chunk metadata, and `search_page` decodes
text only for the grouping window/visible page it actually returns. Quoted
phrases and `content:` verification still request text eagerly, image
hydration keeps its existing deferred path, and direct `hybrid_search` callers
still receive fully populated snippets. No ranking, query parsing, model,
schema or result-format change.

## Measured result

Same corpus, runtime, embedder, queries, fixed scoring clock and fast name-slice
option in both arms; ABBA order with two runs per arm and 15 timed repetitions
per query:

- 46-query median of per-query medians: 2.40 ms -> 2.28 ms (-5%).
- Mean of per-query medians: 2.80 ms -> 2.55 ms (-9%).
- p90 of per-query medians: 3.49 ms -> 3.17 ms (-9%).
- Single-term keyword probes improved by roughly 10-38%: `budget`
  2.48 -> 1.53 ms, `report` 2.22 -> 1.58 ms, `invoice` 2.30 -> 1.59 ms,
  `search index` 3.59 -> 2.85 ms and `release` 2.12 -> 1.44 ms.
- Result payloads were byte-for-byte equal for all 46 queries across all four
  runs, including scores, paths, snippets, totals, facets and grouping.

This is a measured win on one synthetic text corpus and one Windows runtime,
not a universal latency guarantee. Listing/filter queries without ranked text
candidates are unaffected.

## Verification and rollback

Affected tests: `tests/test_deferred_small_snippets.py` plus the existing
search, ranking, hydration and name-index tests (318 passed). Ruff and mypy pass
on the changed module. Disable the option (or revert the commit) to restore
eager small-pool hydration.
