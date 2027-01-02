# Lazy materialization of grouped listing pages

Status: opt-in, AUTOFIND_LAZY_LISTING_PAGE=1 (default OFF).

The compact filter listing already computes an exact ordered range of raw
positions, including a fixed 512-row grouping prefix. Previously it built
all Hit objects and decoded usage/pins for this entire range, including
hundreds of rows which the page cannot show. Deep pages may materialize
nearly twice the grouping window even after skipping provably invisible
raw rows.

ListingSelection hands those same positions to the page stage. Lightweight
anchors carry only fields read by canonical version/copy/screenshot-burst
grouping; no new grouping algorithm, ranking or persistent index is added.
All representatives/members and collapse counts come from the same
group_hits and sha256_for logic. Only the visible positions become ordinary
Hit objects, with exact size/date/usage/pin fields and group metadata. Image
metadata required by the grouping pass is reused for visible anchors, and
only visible tail image metadata is read afterward. Non-visible file usage
and pins are not fetched. The existing compact ordering/skip/facets and
pagination behavior stay unchanged.

The experimental selection is restricted to unsealed read-only Stores,
actual NameIndex instances, a nonnegative explicit grouped page offset
and at least 128 selected positions. Ungrouped, writable, sealed, small,
canonical fallback and ranked/hybrid/exhaustive-content queries retain
their existing paths. No change to legacy database format or security
policy.

## R&D measurement

Same 60k synthetic metadata corpus with 120 directories, multilingual
names, version/copy groups, actual screenshot metadata (time/size,
dimensions/hash), usage and pins. Warm NameIndex, response cache cleared
per request, Fast Name Slice enabled in both arms. With Native Listing
enabled in both arms, six alternating off/on comparisons per case, 45
actual loopback HTTP cases (270 exact full-payload pairs apart from ms;
258 entered lazy selection). Repeat with Native Listing disabled in both
arms: 17 cases, 102 exact pairs; 90 entered lazy selection.

Final run, Native Listing enabled, median milliseconds (17 hit limit):

| Query | Eager | Lazy |
| --- | ---: | ---: |
| ext:py/newest, first page | 6.736 | 5.697 |
| ext:py/newest, offset 600 | 8.650 | 5.769 |
| ext:py/largest, offset 600 | 9.993 | 7.543 |
| type:text/newest, offset 600 | 6.952 | 4.695 |
| type:image/best, offset 600 | 10.180 | 6.305 |
| type:image/newest, offset 600 | 9.559 | 5.742 |

Independent no-native repeat, HTTP ext:py/newest offset 600:
8.540 -> 5.646 ms; type:image/newest offset 600: 9.752 -> 5.939 ms.
Direct native-enabled search_page ext:py/newest offset 600:
7.803 -> 4.114 ms. Ordinary ranked/missing controls do not enter the
lazy selector; some first-page and expensive all-sort controls are
neutral/noisy, not an unconditional speedup.

Separate tracemalloc warm-query experiment (native enabled, median
temporary Python allocation peak): type:image/largest offset 600
1198 -> 511.7 KiB; ext:py/newest around 2058 KiB unchanged because
earlier filtering/facets dominate. This is not process RSS or a universal
RAM reduction claim.

Test via pytest tests/test_lazy_listing_page.py. AutoFind-RND-ListingLazy.cmd
enables both native and lazy listing optimizations in the ordinary isolated
R&D launcher; the two flags remain independent for evaluation.
