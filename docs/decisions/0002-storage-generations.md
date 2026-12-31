# ADR: Transactional cache generations

Use domain-specific monotonic generations updated inside the owning SQLite transaction. Read consumers validate tokens before serving cached data. Do not initialize the feature in a read-only connection. The feature remains opt-in because it adds work to index writes. Preserve compatibility with older indexes.
