# Exact packed filename-tab filter (opt-in)

**Scope:** filter-only search pages in an unsealed index, with a filename-mask
tab active. This includes the built-in Screenshots tab when searching and
user-created tabs with masks such as `photo_*.png`. This is not a change to
indexing, the Recent feed, general full-text search, or fuzzy ranking.

Set `AUTOFIND_NATIVE_TAB_MASKS=1` to opt in on Windows x64; default is off.
The optional export is in the existing SHA-256-checked ABI-1 listing DLL.
Neither a rebuild of the index nor a second copy of the packed paths is needed.
The filter reads the original name index's Python-lowercased UTF-8 path bytes,
ignores directory components, and intersects the eligible mask with an
exact OR of supported patterns. It never mutates the index. The one private
scratch byte per index row is published only on success.

**Narrow contract:** no character classes or question marks. Accept literal,
prefix*suffix and *contains* patterns, up to 16 masks, 256 bytes each and
2,048 bytes combined, on at least 4,096 total rows / 1,024 admitted rows.
Lowered UTF-8 literal bytes preserve exact Unicode comparisons, including
surrogatepass. Malformed bounds/record delimiters, embedded NULs, unsuitable
arrays, non-Windows, an absent DLL, checksum/ABI/export mismatch, a sealed
store and unsupported patterns take the existing path. No new persisted
state or query-response caching is introduced. Do not equate the checksum
test with code signing.

## Reproduce

Run `python tools/bench_tab_masks.py` from the checkout. The benchmark opens
an ephemeral loopback API on a throwaway SQLite database: no user files or
index are opened. Fixture: 24,576 synthetic rows across 768 directories,
mixed repeated filenames, extensions, Unicode, deliberately tied size/time
and group keys. Warm name index; cold HTTP response cache per operation.
The A and B arms both enable the existing fast slicing, native listing and
lazy grouped page flags. Each of the 12 cases receives a reference request
and 2 ABBA rounds. All four B responses and four A repeats per case were
identical to the reference, after excluding only the elapsed-time field.
These are warm metadata searches, not cold application launches.

| Actual HTTP request (median ms, Windows x64) | Off | On |
| --- | ---: | ---: |
| `photo_*.png` user tab, newest | 28.17 | 7.02 |
| Mixed suffix / prefix / contains masks, newest | 28.94 | 6.42 |
| Absent prefix + suffix | 24.67 | 3.05 |
| Built-in Screenshots, newest | 10.42 | 7.59 |
| Common suffix pair, newest | 7.83 | 5.26 |
| Absent simple suffix (control) | 2.68 | 2.67 |
| No tab, newest (control) | 4.86 | 4.94 |
| `photo_*.png`, largest, offset 17 | 30.85 | 7.63 |
| Mixed masks, name, offset 29 | 25.90 | 7.19 |
| `photo_*.png`, size-filtered | 9.77 | 4.16 |

For `photo_*.png` alone the filter stage dropped 21.51 → 0.51 ms;
Screenshots filtering 4.46 → 0.57 ms. The existing Python predicate handled
the narrow one-directory query and a tab using glob classes unchanged.
Control timing noise is not evidence of speedups. No peak-RSS or overall
search-speed improvement is claimed.

The Windows library is rebuilt using the existing recipe in
`native/listing/README.md`; `masks.rs` is a sibling module, with no dependency
downloads. Module tests additionally compare against independent Python
`fnmatchcase` on Unicode, case expansion, surrogates, ties/strides and
unaligned sidecar tables; failure tests keep existing masks intact.
