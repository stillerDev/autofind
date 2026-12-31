# ADR: Batch transactional generation changes

Coalesce generation updates in owned bulk-write transactions. Publish the domain update atomically with the data write; external readers cannot see a new generation before commit. Preserve rollback behavior, legacy trigger compatibility and unbatched fallback. Optional generation batching requires the generation clock.
