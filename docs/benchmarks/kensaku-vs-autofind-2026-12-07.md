# Kensaku vs AutoFind: benchmark run, 2026-12-07

## Summary

Both products indexed the same isolated synthetic corpus with 10,001 documents.
Fresh indexing took 6.6 s for AutoFind and 5.81 s for Kensaku. On 100 identical
cache-miss HTTP probes, AutoFind won 86/100, with a 2.7x median per-query
advantage. With AutoFind's response cache warm, it won all 100 probes at a
33.7x median ratio. Kensaku's fresh CLI process was faster to query an already
running service.

These are narrow lexical-search and text-indexing measurements. They do not
establish a general winner: the corpus is synthetic, the result sets differ,
and ranking quality was not judged against labeled relevance data.

## Environment and fixture

- AutoFind app `1.0.2`, code commit `fd1d606dc969f524a140321f9466326f10fd5342`.
- Kensaku `v1.0.20-5`, code commit
  `9619248b8edb8a083c074f57657736693258c724` from
  [yjid/kensaku](https://github.com/yjid/kensaku).
- Windows 11 build 26200, 12 logical CPUs; both indexers used 8 workers.
- Deterministic English/Russian content, seed 7, six text formats (`.txt`,
  `.md`, `.py`, `.json`, `.csv`, `.log`). The 1k fixture had 1,000 documents;
  the 10k fixture had 10,001 after adding one extra `.txt` document.
- Both products used separate temporary data homes. Neither personal index was
  opened or changed. AutoFind used the hashing embedder; Kensaku semantics were
  disabled. OCR was disabled for both.
- The verified 10k Kensaku index contains 10,001 live Tantivy documents
  (`meta.json` segment counts) and its crawl reports 10,001 text extractions.
  AutoFind indexed all 10,001 fixture files. This full-content index was used
  for the paired search runs.

## Indexing

| Fixture | Scenario | AutoFind | Kensaku |
|---|---|---:|---:|
| 1,000 docs | Fresh index | 1.2 s; 830 docs/s | 0.70 s; 1,429 docs/s |
| 1,000 docs | No-op rescan | 0.1 s | 0.691 s |
| 10,001 docs | Fresh index | 6.6 s; 1,515 docs/s | 5.81 s; 1,721 docs/s |
| 10,001 docs | No-op rescan | 0.4 s | 0.642 s |
| 10,001 docs | One changed document, full rescan | 1.0 s; 1 indexed | 1.00 s; 1 re-read |
| 10,001 docs | Active index files at end of paired run | 10.42 MB (4 files) | 10.53 MB (44 files) |

Kensaku reports 10,013 walked entries on the 10k fixture because its walker
counts directory entries too; its full-text extraction count is 10,001.
AutoFind's worker count is explicitly set to 8. Kensaku reports 8 extraction
workers.

## Search latency

The 100 probes cover Latin terms, Cyrillic terms, phrases, query operators,
paths/extensions/dates, Unicode, and edge cases. Each engine received the same
query and result limit (12). Warm mode measures the products' response-cache
behavior. Cache-miss mode adds a unique ignored nonce to each request and
`warmup=1`, bypassing AutoFind's HTTP response cache without recording a recent
search. Each query has one warm-up in warm mode and seven timed HTTP requests.

| Query group | Warm AutoFind | Warm Kensaku | Cache miss AutoFind | Cache miss Kensaku |
|---|---:|---:|---:|---:|
| Latin terms (25) | 0.28 ms | 9.56 ms | 3.03 ms | 9.17 ms |
| Cyrillic terms (20) | 0.27 ms | 7.82 ms | 3.09 ms | 8.15 ms |
| Phrases (20) | 0.23 ms | 8.05 ms | 3.75 ms | 8.26 ms |
| Query operators (15) | 0.28 ms | 4.23 ms | 6.51 ms | 3.97 ms |
| Mixed and edge cases (20) | 0.28 ms | 8.41 ms | 3.13 ms | 7.77 ms |

AutoFind won 100/100 warm probes (33.7x median per-query ratio) and 86/100
cache-miss probes (2.7x median per-query ratio). Kensaku won 12/15 cache-miss
operator probes; AutoFind's query-language parsing costs more in that group.
These ratios are medians of per-query speed ratios, not ratios of group
medians.

A separate 35-query run with 15 repetitions measured top-five result overlap.
The mean Jaccard overlap was 0.129. The median of per-query median latencies
was 0.283 ms for AutoFind and 8.032 ms for Kensaku; the median of per-query
p95 values was 0.402 ms and 30.200 ms. Low overlap means the products often
return different files; it is not an accuracy score. The synthetic corpus has
no labeled relevance judgments, and many probes have no matching document.

## Startup, memory, and index size

For three fresh CLI processes querying already-running servers, median time was
112.2 ms for Kensaku, 350.5 ms for AutoFind's server-delegating CLI, and 347.4
ms for AutoFind's local CLI. This is client-process startup plus a query; it is
not cold server startup or a cold index load.

RSS after the warm query run was 75.5 MiB for AutoFind and 31.7 MiB for
Kensaku. The active index files at the end of the paired run occupied 10.42 MB
and 10.53 MB, respectively. Index files include database/WAL/sidecars and
Tantivy metadata/segments; model files and the source corpus are excluded.

## Raw results

- [100-query warm results (JSON)](data/bench100-warm.json)
- [100-query warm results (Markdown)](data/bench100-warm.md)
- [100-query cache-miss results (JSON)](data/bench100-miss.json)
- [100-query cache-miss results (Markdown)](data/bench100-miss.md)
- [35-query latency, RSS, disk, and top-five overlap (JSON)](data/bench_compare-35.json)

## Reproduction

Generate a fixture with `tools/make_corpus.py --root <fixture> --files 10000
--seed 7`, then add one UTF-8 file at
`shard0000/part000/file0000000.txt`. Index the exact same fixture with AutoFind
(`tools/bench_scale.py`, hashing embedder, 8 workers). Copy
[`tools/kensaku_crawl_bench.rs`](../../tools/kensaku_crawl_bench.rs) to Kensaku's
`src-tauri/examples/crawl_bench.rs`, set `KENSAKU_DATA_DIR` to a disposable
`%TEMP%\kensaku-crawl-bench-<unique-id>` home, and run it with the release
profile (semantics and OCR off). The harness enforces that path before cleanup.
Then start both local HTTP services against those isolated indexes and run
`tools/bench100.py --repeat 7 --cache-mode warm`, followed by
`tools/bench100.py --repeat 7 --cache-mode miss`. Set `AUTOFIND_HOME`,
`KENSAKU_DATA_DIR`, `KENSAKU_EXE`, `KENSAKU_GIT_SHA`, and `BENCH_DATASET`;
outputs go to `AUTOFIND_BENCH_OUT` or `--out`.

OCR, semantic search, PDFs/Office/email archives, very large files, and corpus
scales above 10k remain separate benchmark scenarios. They need their own
fixtures and model/settings disclosure before results can be compared.
