# ADR: Document-date receipts and no-op writer opening

Persist exact positive and negative date-probe receipts tied to file identity, avoiding repeated header reads when unchanged. Re-probe when identity or extraction policy changes. Opening a current schema should avoid redundant schema and metadata mutations; preserve explicit migration and missing-state initialization paths.
