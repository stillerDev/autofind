# ADR: Bounded recoverable indexing

Use a unified mixed extraction stream with a bounded heavy-task staging queue. Isolate extraction failures per file, validate stale-file receipts before committing, and support cooperative cancellation and checkpoint resume. Preserve metadata, privacy rules, and native reader parity. Heavy stages have bounded queue depth; extraction workloads and OCR still affect actual RAM.
