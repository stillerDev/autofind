# Bind ignore rules to the current directory listing

W1 already found only the *ancestor* manifests, rather than looking at every
sibling manifest ever discovered. A profile still found 43,712 rule-group
evaluations for 10,712 ordinary children: every file rebuilt the same ancestor
chain and tested the same parent-directory rules. Bind the applicable rules
once, after reading the current directory's manifests. Per-child decisions
still apply all matching rules in order, including negations. There is no
cross-directory or cross-scan cache. The watcher still evaluates independent
paths. Scandir already owns a path string, so use it when the canonical
directory matches, without changing how directories or symlink targets resolve.

## Windows first-index check

Baseline df2297c. Local synthetic tree: 120 leaf directories under two levels,
88 items per leaf (mostly name-only media, plus searchable text/code, ignored
and sensitive names). One root manifest, 12 nested manifests. Fresh empty
SQLite home for every measurement, same OS-cached source tree across arms.
Real run_index, one worker, interactive=True, prune=True, native hashing,
progress callback and cancel check. No real user folders or existing index.

| Median | Baseline | Bound rules |
| --- | ---: | ---: |
| Walk with manifests (6 runs/arm, interleaved) | 224.9 ms | 138.0 ms |
| First index end to end | 1.328 s | 1.229 s |
| Walk without manifests (2 runs/arm, ABBA) | 156.5 ms | 136.0 ms |
| First index without manifests | 1.718 s | 1.639 s |

Rule case: 9,468 indexed, 120 sensitive, zero failures. Without manifests:
10,440 indexed, 120 sensitive, zero failures. Each arm matched file
metadata/digests, packed text bytes, chunk spans, vectors, symbol rows, FTS
counts/term matches and four BM25 result lists. In the first profile the
bound matcher reduced rule-group evaluations to 12,184. In the no-manifest
case the main saving is avoiding redundant path joins. It is a small sample;
other activity was present (even one 1.819 s candidate run with manifests).
The reliable improvement is in the walk; these are not cold-drive/OCR
numbers or a claim that all first runs will finish 39% sooner.
