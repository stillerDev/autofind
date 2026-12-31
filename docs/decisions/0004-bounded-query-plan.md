# ADR: Bounded evidence-first query plan

For eligible scoped queries, apply metadata constraints before lexical and vector retrieval. Keep strict conjunction and exact predicate validation; fall back to the legacy path for unsupported cases. Bound candidate work and preserve grouping and pagination semantics. This plan is opt-in; it can trade latency for recall and deliberately changes some rankings.
