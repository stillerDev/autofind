# ADR-001: Process-owned HTTP/profile lifetime

## Status
Proposed, implementation and synthetic tests prepared for integration.

## Context
AutoFind serves its WebView and CLI HTTP endpoints in one process. Its vault, name/BM25/native vector caches, response cache and pooled Stores are process-wide. The former `start_server()` changed `Handler.config`, `Handler.db_path`, session/MCP tokens and only part of `STATE` when a second listener was created. Closing a listener alone did not join daemon request threads, warmup/reclassification/checkpoint workers, watcher, job, or seal work. A profile lock could release while an old worker still had SQLite access. Health polling also opened a Store during exclusive purge/seal.

## Decision
- Support one active (including retiring) server per process; separate profiles remain supported in separate processes. Refuse a new listener before mutating global state. Build profile-bound handler subclass and fresh `AppState` only after successful bind; use profile-local log and current vault file identity.
- Introduce `ServerLifetime`/`ManagedHTTPServer`: admission counts GET/POST users, tracks startup workers, stop event prevents new admission or periodic work, and shutdown works even when serve_forever never started. A slow drain transfers to a non-daemon retirement worker; profile lock is released only after actual request/background/index/seal/watcher drain and Store/cache closure. Clear stale port promptly; old accepted keep-alive requests cannot access a new profile.
- GUI and CLI transfer their existing acquired app lock through `ProfileRelease`. Bind failure leaves ownership unchanged. A watcher stop timeout is not a successful stop, and its reference cannot be discarded if it still writes.
- Keep existing index access gate for seal/purge; key creation uses exclusive gate as well. Health is liveness while a transition is active and serves last known counts without opening SQLite. Memory eviction also respects the gate.
- Existing REST, MCP, CLI, Store and profile formats remain unchanged. `api.STATE` stays available as the active session facade for compatibility; no new dependencies.

## Alternatives
True in-process multi-profile context variables/DI would not isolate process-wide Vault and legacy native caches without a much larger rewrite. Rejecting concurrent listeners is explicit and safer. Making all HTTP work synchronous would suppress throughput and make long indexing block browsing. Closing without drain leaves stale handles and risks privacy/data integrity.

## Consequences
Normal request admission adds a condition lock pair; no SQLite work under that lock. Shutdown may take longer if an index/OCR job remains active; after a two-second grace the window may disappear but the retiring process retains its profile lock and refuses restart until safe. No promise of instantaneous cancellation. Cleanup failure deliberately refuses handoff; restarting the process is a recovery path. Existing storage-level background builders have their own generation invalidation and may release resources asynchronously; this design does not redesign Store internals. Process-wide profile ownership is now explicit, and service/DB tests must close server fixtures before starting another.
