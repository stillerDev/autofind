# Optional Parquet binary display prefixes

Set `AUTOFIND_PARQUET_BINARY_PREFIX=1` before indexing to avoid creating full Python bytes values from large Arrow binary columns when only the first 160 characters of their `str(bytes)` representation are displayed. Disabled by default; the existing `AUTOFIND_STREAM_PARQUET_ROWS=1` low-memory row mode remains unchanged.

The optimization validates the original complete arrays, preserves nulls, offsets, row order and Python's full-value quote choice, and copies a bounded prefix. It is restricted to CPython, normal and large binary Arrow types, and large batches/columns. Other types and unsupported/corrupt arrays retain the original behavior. It does not change content, search results, database schema, or persisted index size.

On an isolated synthetic workload of four Parquet files with eighty 1 MiB binary cells each, peak indexing RSS fell about 20%, and indexing was roughly seven times faster. Mixed long and short binary cells also reduced peak memory. However, the Windows Arrow mimalloc pool retained more resident pages after the all-long workload, despite reporting zero allocated bytes. This is a speed/peak-memory tradeoff, not an unconditional steady-state RAM optimization. No global memory pool release or allocator setting is changed.
