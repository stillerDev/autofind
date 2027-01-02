# Evict superseded packed file-vector cache ownership (opt-in)

The process-wide packed file-vector cache retains one immutable set of IDs and
packed bits. On a committed generation change, its old array remained resident
while the next full array was loaded. Both allocations may peak together even
when no other request is still using the old array.

`AUTOFIND_EVICT_STALE_FILEVECS=1` drops the old cache ownership before rebuilding
only for a verified-call path, when the old bit array is at least 8 MiB and the
new cache key proves a strictly newer generation of the same scoped cache.
Recognized scopes are the same reader nonce/file identity/dimension with
monotonic SQLite data version and local generation, the same database identity,
schema/epoch/dimension with a higher file-vector revision, and the same unsealed
vector-domain generation clock with a higher value. Unknown or absent keys,
other readers/profiles/dimensions, different epoch/schema/identity, decreasing
markers and non-verified loads retain the established path. Default is off.

The cache lock covers ownership change and loading as before. Other consumers
hold normal immutable NumPy references, which remain valid after cache eviction;
there is no close/unmap call. If a reader still holds the old array, memory is
not released until that caller drops it. The preexisting post-load generation
verification remains the only condition for publishing a new cache entry. If
that verification fails, the stale cache may have been discarded, but no
unverified result is cached. Cache hits, ranking and stored index are unchanged.

## Measurement

Windows desktop, Python 3.13, synthetic SQLite index with 400,000 file rows and
random seeded 384-bit vectors. Fresh independent process per ABBA arm, real
read-only `Store.knn`, packed stream and native filevec enabled. Warm the
cache, commit one vector change through a separate SQLite connection, and run
an actual refresh and repeated no-change query. psutil sampled peak tree working
set and USS every 15ms. Exact warm and refreshed packed SHA-256, ordered top-20
IDs/scores and repeated warm cache identity in all eight runs.

| Token scope | Peak tree WS (MiB) | Peak tree USS (MiB) | Refresh wall (s) |
| --- | ---: | ---: | ---: |
| legacy reader | 91.34 -> 75.47 (-17.4%) | 76.29 -> 48.73 (-36.1%) | .289 -> .264 |
| opt-in revision | 87.79 -> 75.99 (-13.4%) | 67.04 -> 53.81 (-19.7%) | .281 -> .282 |

Wall time is noisy, not a broad search speed claim. Main savings apply during
same-scoped large-array cache replacement, not at idle or unchanged warm search.
A separate 1,000-row ABBA control (below threshold) had exact results and roughly
44 MiB WS across all runs. Tests also cover all three real Store generation key
forms, rollback, an active immutable consumer in a separate thread, array
lifetime, rejection of foreign/stale/protected keys, and no publication after a
failed generation recheck.
