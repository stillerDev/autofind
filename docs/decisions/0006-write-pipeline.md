# ADR: Prepare documents before persistence

Move document preparation outside the write transaction and persist prepared date receipts with chunks. Avoid redundant writes for unchanged contents while preserving metadata, fingerprints and search evidence. Reject failed forced reindex outcomes and revalidate file identity before committing. Keep extraction and storage responsibilities separate.
