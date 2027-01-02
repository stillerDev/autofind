"""Indexing pipeline: scan -> extract / OCR -> chunk -> embed -> store.

Documents and screenshots share one chunks table, so a single query returns a
PDF and a screenshot side by side. Images additionally get a thumbnail and a
visual vector, which is what powers "show me similar screenshots".

Extraction runs in a pool of worker processes (see `_prepared_entries`): the
cost per file is dominated by PDF/Office parsing and OCR, which is where the
seconds go, while the main process keeps the one thing that must stay single
-owner — the SQLite connection — and only writes. Embedding moved into the
workers too: a batch of chunks is cheap to pickle next to the text it came
from, and the main process no longer waits on the model at all.
"""

from __future__ import annotations

import itertools
import os
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import (
    FIRST_COMPLETED,
    BrokenExecutor,
    Future,
    wait,
)
from pathlib import Path

from . import lifespan
from .chunker import chunk_spans, normalize
from .compact_paths import CompactPathSet
from .config import IndexConfig
from .extract.dates import find_doc_date
from .group import dhash
from .images import load_image, thumbnail_bytes, visual_features
from .index_checkpoint import (
    indexing_checkpoint_policy,
    indexing_temp_store_policy,
    trim_large_index_wal,
)
from .index_decide import assert_snapshot_current, metadata_is_unchanged
from .index_extract import _extract_batch_job, _extract_image_job, _extract_text_job
from .index_finalize import (
    backfill_doc_dates,  # noqa: F401
    backfill_phash,  # noqa: F401
    backfill_symbols,  # noqa: F401
    finalize_index,
)
from .index_finalize import verify_index_integrity as _verify_index_integrity  # noqa: F401
from .index_native import native_text as _native_text  # noqa: F401
from .index_persist import PreparedReuseInvalid, atomic_file_write
from .index_persist import store_prepared as _store_prepared
from .index_pool import (
    HEAVY_KINDS,
    MAX_POOL_RESTARTS,
    _extend_name_only_preview,
    _job_batches,
    _log_index_crash,
    _open_pool,
    _worth_a_pool,
    default_workers,
    interactive_workers,
    physical_cores,
    worker_budget,
)
from .index_results import FileResult
from .index_scan import scan_entries
from .index_stats import IndexStats, SensitiveScanReport
from .index_workers import (
    lower_priority as _lower_priority,
)
from .index_workers import worker_embedder as _worker_embedder  # noqa: F401
from .index_workers import (
    worker_embedder_preference as _worker_embedder_preference,
)
from .index_workers import worker_init as _worker_init  # noqa: F401
from .index_workers import worker_visual as _worker_visual  # noqa: F401
from .ocr import OcrUnavailable, ocr_image, reset_fallbacks
from .scanner import DEFERRED_TEXT_OR_OTHER, dedupe_roots, kind_for, sha256_file
from .store import FileWriteTransactionLost, Store

Progress = Callable[[int, int, str, str], None]


class IndexCancelled(RuntimeError):
    """The caller cancelled a run; committed checkpoints remain resumable."""


def _check_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise IndexCancelled("indexing cancelled")


def _interactive_workers(workers: int) -> int:
    return interactive_workers(workers, physical_cores)


def _worker_budget(file_count: int, heavy: int) -> int:
    return worker_budget(file_count, heavy, physical_cores, os.cpu_count)


def _default_workers(todo: Sequence[tuple[int, object]]) -> int:
    return default_workers(todo, physical_cores, os.cpu_count)


def _apply_nice() -> None:
    """AUTOFIND_NICE=1 lowers this process to below-normal priority: the
    indexer keeps working while the foreground app stays responsive."""
    if os.environ.get("AUTOFIND_NICE") != "1":
        return
    _lower_priority()


def run_index(
    roots: Sequence[str | Path],
    config: IndexConfig,
    store: Store,
    embedder,
    visual=None,
    prune: bool = False,
    progress: Progress | None = None,
    commit_every: int = 10000,
    workers: int | None = None,
    interactive: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> IndexStats:
    _apply_nice()
    started = time.perf_counter()
    # The root list can carry repeats — the same folder twice, or a folder and
    # its subfolder side by side — and every caller feeds it straight from user
    # input. Cleaning it once here is the guarantee every entry point shares.
    roots = dedupe_roots(roots)
    # A folder of photographs teaches the OCR fallback chain nothing; a folder of
    # screenshots teaches it everything. Start each run with a clean slate so the
    # verdict from the previous folder does not carry over.
    reset_fallbacks()
    # Upgrades and killed downloads leave dead weight (old import backups,
    # .part staging, updater temp dirs of dead processes) in the data
    # directory. An index run already walks everything, so the same pass
    # cleans up quietly first; failures are non-fatal by design.
    try:
        from .maintenance import cleanup_stale_artifacts

        cleanup_stale_artifacts(config.home)
    except Exception:
        pass  # maintenance must never block indexing
    blocked = SensitiveScanReport(bounded=os.environ.get("AUTOFIND_BOUNDED_SCAN_REPORT", "0") == "1")
    # The walk reports itself as a scan phase with no total: no percent can
    # be honest before the corpus size is known, so the UI shows found
    # files instead of a bar racing to 100%.
    # Keep filtering lazy: the next pipeline stage consumes entries in bounded
    # metadata batches rather than materialising the tree in memory.
    scan_errors: list[tuple[str, str]] = []
    seen: set[str] | CompactPathSet | None = (
        (CompactPathSet() if os.environ.get("AUTOFIND_COMPACT_SCAN_PATHS", "0") == "1" else set())
        if prune else None
    )
    roots, scanned_entries = scan_entries(
        roots, config, blocked, scan_errors,
        defer_unknown=True,
        checkpoint=(lambda: _check_cancel(cancel_check)) if cancel_check is not None else None,
        shared_seen=seen if isinstance(seen, CompactPathSet) else None,
    )
    scan_owns_seen = isinstance(seen, CompactPathSet) and len(roots) == 1
    stats = IndexStats(scanned=0, sensitive=len(blocked), sensitive_examples=blocked.examples())
    # A store that starts empty cannot contain a stale path to preserve as a
    # rename. Snapshot this once so a fresh full build can skip one indexed SHA
    # lookup per file. On an existing index, keep the rename check enabled.
    try:
        has_indexed_rows = bool(
            store.conn.execute("SELECT EXISTS(SELECT 1 FROM file_rows LIMIT 1)").fetchone()[0]
        )
    except sqlite3.Error:
        has_indexed_rows = True
    metadata_batch_size = 256
    heavy_window_size = 256
    position = 0
    marked_new: set[str] = set()
    scan_elapsed = 0.0
    decide_elapsed = 0.0

    def decided_entries():
        nonlocal position, scan_elapsed, decide_elapsed
        entries = iter(scanned_entries)
        deferred_heavy = []

        def emit(tasks):
            for file_position, entry, was_new in tasks:
                _check_cancel(cancel_check)
                if was_new:
                    store.mark_new(entry.path)
                    marked_new.add(entry.path)
                yield file_position, entry

        while True:
            _check_cancel(cancel_check)
            scan_mark = time.perf_counter()
            batch = list(itertools.islice(entries, metadata_batch_size))
            scan_elapsed += time.perf_counter() - scan_mark
            if not batch:
                break
            batch_start = position + 1
            position += len(batch)
            stats.scanned = position
            if progress and position % 250 < len(batch):
                progress(position, 0, "scan", batch[-1].path)
            decide_mark = time.perf_counter()
            image_batch = any(entry.kind == "image" for entry in batch)
            try:
                paths = [entry.path for entry in batch]
                metadata = (store.file_stats_batch(paths, include_image_payload=True)
                            if image_batch else store.file_stats_batch(paths))
            except sqlite3.Error:
                metadata = None
            ready = []
            for offset, entry in enumerate(batch):
                file_position = batch_start + offset
                if seen is not None and not scan_owns_seen:
                    seen.add(entry.path)
                was_new = False
                try:
                    existing = metadata[offset] if metadata is not None else store.get_file(entry.path)
                    was_new = existing is None or existing["size"] is None
                    if metadata_is_unchanged(entry, existing):
                        # A canonical image digest can be verified in the same
                        # metadata snapshot. Aliases/missing payloads still
                        # require the existing live-twin fallback.
                        if (entry.kind != "image"
                                or (image_batch and metadata is not None and existing["own_image_payload"])
                                or store.image_payload_available(entry.path)):
                            stats.skipped += 1
                            continue
                    # Unknown in-bounds files can only be text or other. If
                    # metadata already said unchanged, neither classification
                    # would trigger work; avoid opening that file at all.
                    if entry.kind == DEFERRED_TEXT_OR_OTHER:
                        entry.kind = kind_for(entry.path)
                    if not was_new and (entry.kind != "image" or os.environ.get("AUTOFIND_IMAGE_DIGEST_HINT") == "1"):
                        entry.indexed_digest = existing["sha256"]
                except Exception as exc:
                    stats.failed += 1
                    stats.errors.append((entry.path, f"{type(exc).__name__}: {exc}"))
                    continue
                ready.append((file_position, entry, was_new))
            decide_elapsed += time.perf_counter() - decide_mark
            # Keep cheap files ahead of document parsers/imports for small
            # mixed runs, but never accumulate an unbounded heavy backlog.
            ready.sort(key=lambda item: (item[1].kind in HEAVY_KINDS, item[1].size))
            for task in ready:
                if task[1].kind not in HEAVY_KINDS:
                    yield from emit((task,))
                else:
                    deferred_heavy.append(task)
                    if len(deferred_heavy) >= heavy_window_size:
                        deferred_heavy.sort(key=lambda item: item[1].size)
                        yield from emit(deferred_heavy)
                        deferred_heavy.clear()
        stats.sensitive = len(blocked)
        stats.sensitive_examples = blocked.examples()
        stats.timings["scan"] = scan_elapsed
        stats.timings["decide"] = decide_elapsed
        if progress:
            progress(stats.scanned, 0, "scan", "")
        deferred_heavy.sort(key=lambda item: item[1].size)
        yield from emit(deferred_heavy)

    extract_started = time.perf_counter()
    with indexing_checkpoint_policy(store), indexing_temp_store_policy(store):
        try:
            _run_extraction_stream(
                decided_entries(), config, store, embedder, visual, stats,
                progress, commit_every, workers, interactive,
                allow_stale_rename=has_indexed_rows,
                cancel_check=cancel_check, on_processed=marked_new.discard,
            )
            stats.timings["extract_wall"] = time.perf_counter() - extract_started
            _check_cancel(cancel_check)

            # A missing drive or unreadable directory makes an incomplete scan.
            # Never interpret that as deletion of every unseen row.
            if scan_errors:
                stats.errors.extend(scan_errors)
                if prune:
                    stats.errors.append(("", "prune skipped because the filesystem scan was incomplete"))
            finalize_index(store, stats, prune and not scan_errors, seen, roots, progress)
            # Keep unchanged runs write-free and partial/cancelled scans out of
            # optional maintenance. Checkpointing remains SQLite-owned.
            if not stats.failed and not scan_errors and (stats.indexed or stats.pruned
                                                         or stats.rehashed or stats.symbols or stats.doc_dates):
                trim_started = time.perf_counter()
                if trim_large_index_wal(store):
                    stats.timings["wal_trim"] = time.perf_counter() - trim_started
        except BaseException:
            # Keep durable checkpoints, never commit an interrupted pending batch
            # through a caller's context manager, and never prune a partial scan.
            store.rollback()
            raise
        finally:
            for path in marked_new:
                store.end_new(path)
    stats.seconds = time.perf_counter() - started
    return stats



def _run_extraction_stream(
    todo, config, store, embedder, visual, stats, progress, commit_every,
    workers, interactive, allow_stale_rename=True, cancel_check=None,
    on_processed=None,
):
    """Bounded scan/extract/persist pipeline with one recoverable pool.

    Only this parent owns persistence. Queued work has not changed the index;
    on a broken executor only jobs not yet handed to the writer are retried.
    Input-byte bounds are a scheduling estimate, not a hard RSS bound for
    decompressed documents or OCR models.
    """
    source = iter(todo)
    preview = list(itertools.islice(source, 1000))
    if not preview:
        return
    if workers is None:
        workers = config.extract_workers
    auto = workers == 0
    if workers <= 0:
        heavy = sum(1 for _, entry in preview if entry.kind in HEAVY_KINDS)
        workers = _worker_budget(len(preview), heavy)
    if interactive:
        workers = _interactive_workers(workers)
    preference = _worker_embedder_preference(embedder)
    use_pool = (
        workers != 1 and preference is not None
        and (not auto or _worth_a_pool(preview, getattr(embedder, "semantic", False)))
    )
    # Do not let a local batch overtake a content worker: fresh row IDs can
    # participate in fuzzy tie-breaking. Prove the whole pending queue is
    # name-only before choosing this route, with a bounded extension to the
    # normal 1,000-entry scheduling preview. Use the original preview for
    # worker allocation so encountering content does not change its policy.
    local_name_only = (use_pool and os.environ.get("AUTOFIND_LOCAL_NAME_ONLY_BATCHES", "0") == "1"
                       and _extend_name_only_preview(preview, source))
    pending = itertools.chain(preview, source)
    batches = iter(_job_batches(pending, byte_budget=2 * 1024**2))
    retries = deque()
    futures = {}
    staged = None
    bytes_inflight = 0
    # Prevent a queue of very large documents from multiplying IPC/input
    # memory. A single oversize job is admitted when nothing else is pending.
    byte_limit = min(64 * 1024**2, max(16 * 1024**2, workers * 8 * 1024**2))
    capacity = max(1, workers * 4)
    commit_every = max(1, commit_every)
    done = 0
    committed = 0
    restarts = 0
    last_commit = time.monotonic()
    pool = None

    def checkpoint(force=False):
        nonlocal committed, last_commit
        if not force and done == committed:
            return
        if force or done - committed >= commit_every or (
            done != committed and time.monotonic() - last_commit >= (0.25 if interactive else 2.0)
        ):
            store.commit()
            committed = done
            last_commit = time.monotonic()

    def report(entry, status):
        nonlocal done
        done += 1
        if on_processed is not None:
            on_processed(entry.path)
        checkpoint()
        _check_cancel(cancel_check)
        # Until the scanner has finished, its scan count is not a denominator.
        if progress is not None and "scan" in stats.timings:
            finished = min(stats.scanned, stats.indexed + stats.skipped + stats.failed)
            progress(finished, stats.scanned, status, entry.path)

    def store_sequential(entry):
        _check_cancel(cancel_check)
        status = _store_one(
            1, entry, config, store, embedder, visual, stats,
            None, len_todo=1, done_before=0, commit_every=None,
            allow_stale_rename=allow_stale_rename,
        )
        report(entry, status)

    def store_sequential_batch(jobs):
        # Prepare bounded text jobs before entering the per-file savepoints.
        # Interactive writers release the previous burst before reading or
        # embedding; offline CLI keeps its existing batched checkpoint cadence.
        if not jobs:
            return
        if interactive and done != committed:
            checkpoint(force=True)
        if any(entry.kind == "image" for _, entry in jobs):
            # Preserve the selected sequential visual/OCR and duplicate policy.
            for _, entry in jobs:
                store_sequential(entry)
            return
        ready = []
        prepared_cache: dict[bytes, dict] = {}
        for _, entry in jobs:
            _check_cancel(cancel_check)
            ready.append((entry, _prepare_text_file(entry, config, store, embedder, prepared_cache=prepared_cache)))
        store_results(ready)

    def prepare_result(entry, result):
        if not isinstance(result, FileResult):
            result = FileResult.from_payload(entry.kind, result)
        for key, value in (result.get("timing") or {}).items():
            stats.timings[key] = stats.timings.get(key, 0.0) + float(value)
        if result.outcome != "error":
            assert_snapshot_current(entry)
        return result

    def store_result(entry, result):
        _check_cancel(cancel_check)
        mark = time.perf_counter()
        try:
            result = prepare_result(entry, result)
            status = _store_prepared(entry, result, store, stats, allow_stale_rename)
        except PreparedReuseInvalid:
            # The worker omitted the body based on a stale digest hint.
            # Commit earlier completed files, retry full preparation outside
            # that write transaction and never claim an unverified skip.
            checkpoint(force=True)
            status = _store_one(
                1, entry, config, store, embedder, visual, stats,
                None, len_todo=1, done_before=0, commit_every=None,
                allow_stale_rename=allow_stale_rename, allow_reuse=False,
            )
        except FileWriteTransactionLost:
            raise
        except Exception as exc:
            stats.failed += 1
            stats.errors.append((entry.path, f"{type(exc).__name__}: {exc}"))
            status = "error"
        finally:
            store.end_new(entry.path)
        stats.timings["store"] = stats.timings.get("store", 0.0) + time.perf_counter() - mark
        report(entry, status)

    # Batch persistence writes ahead of individual progress/checkpoint calls.
    # Observable or cancellable runs must retain the per-file boundary: a
    # callback can interrupt after one report, not after an unseen group.
    batch_file_writes = (os.environ.get("AUTOFIND_BATCH_FILE_WRITES", "0") == "1"
                         and not interactive and progress is None and cancel_check is None)
    stat_counters = ("indexed", "skipped", "chunks", "images", "symbols",
                     "duplicates", "ocr_empty", "failed")

    def store_results(items):
        """Persist a prepared batch under one savepoint, replaying per file on failure.

        One SQLite SAVEPOINT/RELEASE pair per file costs more than the rows
        themselves on a fresh index. A batch shares one savepoint; if any
        file raises (a rejected insert or stale reuse hint), the batch is
        rolled back and the same items are replayed through `store_result`,
        whose per-file savepoint isolates exactly the failing file as before.
        An interrupt is rolled back and propagated, never retried. Default
        off: `AUTOFIND_BATCH_FILE_WRITES=1` for quiet offline runs.
        """
        items = list(items)
        if len(items) <= 1 or not batch_file_writes:
            for entry, result in items:
                store_result(entry, result)
            return
        pending = store._pending_fts_rows
        pending_count = len(pending)
        revision_dirty = store._content_revision_dirty
        new_flags = [(entry.path, store.is_new(entry.path)) for entry, _ in items]
        counters = {name: getattr(stats, name) for name in stat_counters}
        errors_len = len(stats.errors)
        timings = dict(stats.timings)
        store._begin_write()
        store.conn.execute("SAVEPOINT autofind_file_batch")
        statuses = []
        try:
            for entry, result in items:
                _check_cancel(cancel_check)
                mark = time.perf_counter()
                try:
                    prepared = prepare_result(entry, result)
                    status = _store_prepared(
                        entry, prepared, store, stats, allow_stale_rename, atomic=False,
                    )
                finally:
                    store.end_new(entry.path)
                stats.timings["store"] = stats.timings.get("store", 0.0) + time.perf_counter() - mark
                statuses.append((entry, status))
            store.conn.execute("RELEASE autofind_file_batch")
        except BaseException as exc:
            try:
                store.conn.execute("ROLLBACK TO autofind_file_batch")
                store.conn.execute("RELEASE autofind_file_batch")
            except sqlite3.Error as rollback_error:
                # SQLITE_FULL/ROLLBACK may have aborted the whole batch.
                store.rollback()
                raise FileWriteTransactionLost("SQLite lost the indexing batch") from rollback_error
            del pending[pending_count:]
            store._pending_fts_rows = pending
            # Mirror Store.file_savepoint: a revision flush inside the rejected
            # batch must not consume the earlier transaction's dirty marker.
            store._content_revision_dirty |= revision_dirty
            store._invalidate_vectors()
            for name, value in counters.items():
                setattr(stats, name, value)
            stats.timings.clear()
            stats.timings.update(timings)
            del stats.errors[errors_len:]
            for path, flag in new_flags:
                if flag:
                    store.mark_new(path)
                else:
                    store.end_new(path)
            if (not isinstance(exc, Exception)
                    or isinstance(exc, (IndexCancelled, FileWriteTransactionLost))):
                raise
            for entry, result in items:
                store_result(entry, result)
            return
        for entry, status in statuses:
            report(entry, status)

    def batch_for(jobs):
        if len(jobs) == 1 and jobs[0][1].kind == "image":
            return _extract_image_job, jobs[0][1], jobs
        return _extract_batch_job, jobs, jobs

    def next_batch():
        return batch_for(retries.popleft()) if retries else next(batches, None)

    def job_weight(jobs):
        return sum(max(0, getattr(entry, "size", 0)) for _, entry in jobs if entry.kind != "other")

    def sequential_fallback():
        if staged is not None:
            store_sequential_batch(staged[2])
        while retries:
            store_sequential_batch(retries.popleft())
        for _, _, jobs in batches:
            store_sequential_batch(jobs)

    def recover(exc, jobs=()):
        """Retire the old executor before opening its replacement."""
        nonlocal pool, bytes_inflight, restarts
        # A submit failure or a failed result leaves these jobs unpersisted.
        # Completed futures which were not consumed are also safe to retry.
        if jobs:
            retries.appendleft(jobs)
        retries.extend(item[0] for item in futures.values())
        futures.clear()
        bytes_inflight = 0
        checkpoint(force=True)
        old_pool, pool = pool, None
        if old_pool is not None:
            old_pool.shutdown(cancel_futures=True)
        restarts += 1
        stats.worker_restarts = restarts
        reason = f"{type(exc).__name__}: {exc}"
        stats.errors.append(("", f"worker pool died; restart {restarts}/{MAX_POOL_RESTARTS}: {reason}"))
        _log_index_crash(
            config, f"worker pool died; restart={restarts}/{MAX_POOL_RESTARTS}; "
            f"pending={sum(map(len, retries))}; workers={workers}; {reason}",
        )
        _check_cancel(cancel_check)
        if restarts < MAX_POOL_RESTARTS:
            pool = _open_pool(config, workers, stats, low_priority=interactive,
                              embedder_preference=preference)
        if pool is None:
            stats.errors.append(("", "worker pool unavailable; finishing sequentially"))

    try:
        _check_cancel(cancel_check)
        if use_pool:
            pool = _open_pool(config, workers, stats, low_priority=interactive,
                              embedder_preference=preference)
        if pool is None:
            sequential_fallback()
            return
        while pool is not None:
            _check_cancel(cancel_check)
            while len(futures) < capacity:
                _check_cancel(cancel_check)
                if staged is None:
                    staged = next_batch()
                if staged is None:
                    break
                extract, argument, jobs = staged
                weight = job_weight(jobs)
                if futures and bytes_inflight + weight > byte_limit:
                    break
                staged = None
                try:
                    if local_name_only:
                        # Name-only jobs do not open files or consult worker
                        # state. A ready Future still uses the normal bounded
                        # completion queue and per-file persistence steps.
                        future = Future()
                        try:
                            future.set_result(extract(argument, config))
                        except Exception as exc:
                            future.set_exception(exc)
                    else:
                        future = pool.submit(extract, argument, config)
                except Exception as exc:
                    # Even a failed submit has not modified persisted rows.
                    recover(exc, jobs)
                    break
                futures[future] = (jobs, weight)
                bytes_inflight += weight
            if pool is None:
                break
            if not futures:
                if retries or staged is not None:
                    continue
                break
            # Do not keep interactive writers blocked while the extractor is
            # idle. CLI retains batched commits and the periodic checkpoint.
            if done != committed and interactive and not any(f.done() for f in futures):
                checkpoint(force=True)
            completed, _ = wait(futures, return_when=FIRST_COMPLETED,
                                timeout=0.1 if cancel_check is not None else None)
            _check_cancel(cancel_check)
            for future in completed:
                jobs, weight = futures.pop(future)
                bytes_inflight -= weight
                try:
                    batch = future.result()
                except BrokenExecutor as exc:
                    recover(exc, jobs)
                    break
                except Exception as exc:
                    # Unexpected batch-level failure (e.g. IPC serialization)
                    # is not evidence that every file is broken. Retry entries
                    # through the selected sequential backend.
                    stats.errors.append(("", f"worker batch {type(exc).__name__}: {exc}; retrying {len(jobs)} files"))
                    store_sequential_batch(jobs)
                    continue
                if isinstance(batch, (dict, FileResult)):
                    batch = [batch]
                if not isinstance(batch, (list, tuple)):
                    batch = []
                store_results([
                    (entry, prepared)
                    for (_, entry), prepared in zip(jobs, batch, strict=False)
                ])
                # A short/malformed result cannot silently lose source files.
                store_sequential_batch(jobs[len(batch):])
        if pool is None:
            sequential_fallback()
    finally:
        if pool is not None:
            # Even writer errors, KeyboardInterrupt and cancellation retire
            # workers. Active calls finish; queued futures are cancelled.
            pool.shutdown(cancel_futures=True)


def index_single(store, embedder, path, config) -> int:
    """Re-read one file in this process and rewrite its rows. Returns chunk count."""
    from .scanner import iter_entries

    target = os.path.normcase(str(Path(path).expanduser().resolve()))
    entries = [
        entry
        for entry in iter_entries(
            [Path(path)],
            excluded_dirs=frozenset(),
            max_bytes=config.max_file_bytes,
            min_bytes=0,
            privacy=config.privacy and not config.allow_sensitive,
            categories=config.privacy_categories,
        )
        if os.path.normcase(entry.path) == target
    ]
    if not entries:
        raise ValueError(f"file is missing or excluded by indexing policy: {path}")
    entry = entries[0]
    stats = IndexStats()
    visual = None
    # Explicit reindex always prepares the complete content, even for
    # identical bytes (e.g. changed extraction settings).
    if entry.kind == "image":
        with atomic_file_write(store, stats):
            status = _index_image(entry, config, store, embedder, visual, stats, force=True)
            if status == "undecodable":
                raise ValueError(f"cannot decode {entry.path}")
            assert_snapshot_current(entry)
    else:
        raw = _extract_text_job(entry, config, embedder=embedder, allow_reuse=False)
        if isinstance(raw, FileResult):
            prepared = raw
        elif isinstance(raw, dict):
            prepared = FileResult.from_payload(entry.kind, raw)
        else:
            raise ValueError(f"invalid extraction result for {entry.path}")
        # A forced reindex must not silently commit a failure or a reusable
        # metadata-only result. A successfully extracted empty document
        # (no-text) remains a legitimate request to clear obsolete content.
        if (prepared.outcome == "error" or prepared.get("error")
                or prepared.get("status") in ("error", "undecodable", "same-content", "seen-image")):
            raise ValueError(str(prepared.error or prepared.get("error") or f"cannot decode {entry.path}"))
        assert_snapshot_current(entry)
        _store_prepared(entry, prepared, store, stats, force=True)
    store.commit()
    return stats.chunks


def _prepare_text_file(entry, config, store, embedder, allow_reuse=True, *, prepared_cache=None):
    """Prepare data without opening a SQLite writer savepoint."""
    try:
        # Calls from a normal scan already have a batched advisory digest.
        # Direct/recovery callers can look up an existing row if needed.
        if allow_reuse and not entry.indexed_digest and not store.is_new(entry.path):
            existing = store.get_file(entry.path)
            if existing is not None:
                entry.indexed_digest = existing["sha256"]
        result = _extract_text_job(entry, config, embedder=embedder, allow_reuse=allow_reuse, prepared_cache=prepared_cache)
        return FileResult.from_payload(entry.kind, result)
    except Exception as exc:
        return FileResult.failed(f"{type(exc).__name__}: {exc}")


def _store_one(position, entry, config, store, embedder, visual, stats, progress,
               len_todo: int, done_before: int, commit_every: int | None,
               allow_stale_rename: bool = True, allow_reuse: bool = True) -> str:
    """Sequential recovery retains the chosen embedder and atomic persistence."""
    done = done_before + position
    try:
        if entry.kind == "image":
            with atomic_file_write(store, stats):
                status = _index_image(entry, config, store, embedder, visual, stats)
                assert_snapshot_current(entry)
        else:
            result = _prepare_text_file(entry, config, store, embedder, allow_reuse)
            if result.outcome != "error":
                assert_snapshot_current(entry)
            status = _store_prepared(entry, result, store, stats, allow_stale_rename)
    except FileWriteTransactionLost:
        raise
    except Exception as exc:
        stats.failed += 1
        stats.errors.append((entry.path, f"{type(exc).__name__}: {exc}"))
        status = "error"
    finally:
        store.end_new(entry.path)
    if progress:
        progress(done, done_before + len_todo, status, entry.path)
    if commit_every is not None and position % commit_every == 0:
        store.commit()
    return status



def _index_image(entry, config: IndexConfig, store: Store, embedder, visual, stats: IndexStats, force: bool = False) -> str:
    image = load_image(entry.path)
    if image is None:
        if not force:
            digest = sha256_file(entry.path)
            store.record_name_only(entry.path, entry.size, entry.mtime, digest, "image")
        stats.skipped += 1
        return "undecodable"

    digest = sha256_file(entry.path)
    store.relocate_stale(digest, entry.path)
    duplicate = store.has_live_image_twin(digest, entry.path)
    if not force and duplicate:
        # Keep the copy's file row so name search and the duplicates report
        # still see it — the twin carries the OCR and the image row.
        store.record_name_only(entry.path, entry.size, entry.mtime, digest, "image")
        stats.duplicates += 1
        stats.skipped += 1
        return "duplicate"

    width, height = image.size

    ocr_text = ""
    engine_name = None
    ocr_boxes = None
    if config.ocr_enabled and not lifespan.on_battery():
        try:
            result = ocr_image(
                entry.path, config.ocr_languages, config.ocr_engine,
                cjk=config.ocr_cjk,
                cjk_model=config.ocr_cjk_model,
                cjk_keys=config.ocr_cjk_keys,
            )
            ocr_text = result.text
            engine_name = result.engine
            import json
            ocr_boxes = json.dumps(result.boxes, ensure_ascii=False) if result.boxes else None
        except OcrUnavailable:
            ocr_text = ""
    if not ocr_text.strip():
        stats.ocr_empty += 1

    norm = normalize(ocr_text)
    spans = chunk_spans(norm, config.chunk_chars, config.chunk_overlap) if norm.strip() else []
    chunks = [norm[start:end] for start, end in spans]
    vectors = embedder.encode_passages(chunks) if chunks else None
    doc = find_doc_date(norm) if norm.strip() else None
    thumb = thumbnail_bytes(image, config.thumb_size)
    vector = visual.encode_image(image) if visual is not None else visual_features(image)
    file_id = store.upsert_file(entry.path, entry.size, entry.mtime, digest, "image")
    stats.chunks += store.replace_chunks(file_id, norm, spans, vectors, doc_date=doc)
    store.upsert_image(
        entry.path, file_id, digest, width, height, entry.size, entry.mtime,
        thumb, ocr_text or None, engine_name, vector, phash=dhash(image), ocr_boxes=ocr_boxes,
    )
    stats.images += 1
    stats.indexed += 1
    return "index-image"
