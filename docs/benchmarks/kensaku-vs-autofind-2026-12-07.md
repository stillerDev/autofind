# Kensaku vs AutoFind: benchmark run, 2026-12-07

## Status

This is a partial, reproducible benchmark run. It records AutoFind measurements
on an isolated synthetic corpus and documents why the paired Kensaku run did
not complete. It does not claim an A/B winner.

## Environment and fixture

- AutoFind `1.0.2`, source commit `fd1d606dc969f524a140321f9466326f10fd5342`.
- Kensaku cloned from `yjid/kensaku`, commit
  `9619248b8edb8a083c074f57657736693258c724` (`v1.0.20-5-g9619248`).
- Windows 11, local SSD; fixture and indexes were placed under the chat's
  temporary `work/` directory, separate from both user indexes.
- Deterministic corpus: 10,000 small UTF-8 files across `.txt`, `.md`, `.py`,
  `.json`, `.csv`, and `.log`, English and Russian terms; seed 7.
- AutoFind's measured run used the hashing embedder and OCR disabled. The
  planned Kensaku comparison uses semantics and OCR disabled to exclude model
  download and OCR variability, but it did not run.

## AutoFind measurements

| Scenario | Result |
|---|---:|
| Fresh index, 10,000 files, one worker | 20.1 s; 498 files/s; 10,000 indexed; 0 failed |
| No-op rescan, 10,000 files | 1.0 s; 0 indexed |
| One changed file, corpus rescan | 1.7 s; 1 indexed; 0 failed |
| Main `index.db` after indexing | 6.4 MiB (sidecars excluded) |
| Cold local CLI search, `invoice`, 3 new processes | 355.7, 269.4, 316.7 ms; median 316.7 ms |

The indexing figures are from `tools/bench_scale.py` and the CLI's fresh
indexing summary. Cold CLI includes Python process startup and local database
opening; it is not equivalent to warm in-process HTTP latency. Corpus creation
(16.2 s, 617 files/s) is not included in indexing time.

## Kensaku status

The Kensaku CLI release build completed. The separate end-to-end crawl example
needed `zeroize_derive`, which was fetched, but Cargo then ran out of free disk
space while rebuilding the Kensaku library with the updated dependency lock.
The partial Cargo `target/` directory created for this run was removed after
verifying its resolved path. The available free space still reported zero,
and no Kensaku executable or index remained to serve queries. As a result,
Kensaku indexing, incremental indexing, cold start, query latency, RSS, disk
size, and ranking overlap are **not measured** here.

## Coverage still required for a full A/B

The existing query harness covers literal Latin/Russian terms, phrases, query
operators, paths, extensions, dates, and edge/Unicode terms. The complete run
should also record paired results at 1k/10k/100k/1M files where practical,
fresh/no-op/one-file-change/delete-rescan indexing, name-only versus full-text
queries, warm median and p95 latency, cold startup, process RSS, active index
bytes, and top-result path overlap. OCR, semantic queries, and binary/document
format extraction need separate runs with each feature enabled and its model
dependencies stated; they are not represented by the lexical-only numbers
above.

## Reproduction

Generate the fixture with `tools/make_corpus.py --root <fixture> --files 10000
--seed 7`, then run `tools/bench_scale.py --root <fixture> --home <isolated-home>
--embedder hashing --workers 1 --fresh`. Repeat without `--fresh` for the no-op
scan and after changing one fixture file for the incremental scan.

For paired HTTP measurements, `tools/bench_compare.py` now accepts
`AUTOFIND_TEST_HOME`, `KENSAKU_DATA_DIR`, `KENSAKU_EXE`, and source SHA
environment variables. Start both services against isolated indexes before
running it; do not point it at personal indexes when publishing results.
