# ADR: Optional connection-local WAL checkpoint policy

Apply a guarded checkpoint policy only during actual indexing, restore the previous policy on exit, and keep the default SQLite behavior otherwise. Do not change the durable SQLite format or compression codec. Preserve transaction, crash-recovery and previous-client compatibility. Optional tuning is not a universal throughput guarantee.
