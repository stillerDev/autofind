"""Worker-pool resource policy, lifecycle factory and bounded batching."""

from __future__ import annotations

import os
import struct
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from typing import Any

from .config import IndexConfig
from .index_extract import _extract_batch_job, _extract_image_job
from .index_native import native_text as _native_text
from .index_stats import IndexStats
from .index_workers import worker_init as _worker_init
from .scanner import FileEntry

HEAVY_KINDS = frozenset({"image", "pdf", "docx", "pptx", "xlsx", "epub", "odt"})


def _worth_a_pool(todo: Sequence[tuple[int, FileEntry]], neural: bool) -> bool:
    """Is there enough expensive work to pay for spawning the workers?

    Each Windows spawn re-imports numpy and PIL — a few hundred milliseconds
    per worker, once. A hundred plain-text files extract in less time than
    that; four PDFs or screenshots already cost seconds each, so a handful of
    heavy files tips the balance long before a pile of light ones does. A
    neural embedder counts as heavy work too: its forward pass moves into the
    workers with the text. Volume counts too: a thousand light files in one
    process is a hundred-fold serial stretch of work that parallelises for
    free, so big runs take the pool even when every file is cheap.
    """
    heavy = sum(1 for _, entry in todo if entry.kind in HEAVY_KINDS)
    return heavy >= 4 or len(todo) >= 1000 or (len(todo) >= 40 and neural)


def physical_cores() -> int:
    """Real cores, not hyperthread siblings.

    `os.cpu_count()` counts logical processors: 12 on the 6-core/12-thread
    i5-12400F this was measured on. Sizing the extraction pool by that number
    puts two CPU-bound processes on every physical core, and the window — which
    needs a core of its own for the renderer and the compositor — is the first
    thing to stutter. A core count is a hardware fact, so ask the OS for it.
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        # argtypes matter: without them ctypes passes the buffer as a 32-bit
        # int, truncates the pointer and the call "succeeds" against a bogus
        # address.
        query = kernel32.GetLogicalProcessorInformationEx
        query.argtypes = [wintypes.DWORD, ctypes.c_void_p,
                          ctypes.POINTER(wintypes.DWORD)]
        query.restype = wintypes.BOOL
        relation_processor_core = 0
        length = wintypes.DWORD(0)
        query(relation_processor_core, None, ctypes.byref(length))
        if not length.value:
            return os.cpu_count() or 1
        buffer = ctypes.create_string_buffer(length.value)
        if not query(relation_processor_core, ctypes.cast(buffer, ctypes.c_void_p),
                     ctypes.byref(length)):
            return os.cpu_count() or 1
        # SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX: DWORD Relationship, DWORD
        # Size, then a relation-specific body. Counting the RelationProcessorCore
        # entries counts cores; the buffer is a packed run of them.
        count = 0
        offset = 0
        while offset + 8 <= length.value:
            relationship, size = struct.unpack_from("<II", buffer.raw, offset)
            if size <= 8:
                break
            if relationship == relation_processor_core:
                count += 1
            offset += size
        return count or (os.cpu_count() or 1)
    except Exception:
        try:
            get_affinity = getattr(os, "sched_getaffinity", None)
            if get_affinity is not None:
                return len(get_affinity(0))
        except Exception:
            pass
        return os.cpu_count() or 1


def interactive_workers(
    workers: int, physical_core_count: Callable[[], int] = physical_cores
) -> int:
    """Pool size for a run started from the window: leave cores for the UI.

    An index run started from the window shares the machine with the renderer,
    the compositor and whatever else the user has open. Using every core turns
    a 2.3x-slower desktop into a "the window is lagging" report, so leave real
    headroom: two physical cores when there are enough to spare, one otherwise.
    Throughput on an idle machine barely moves — the workers still take every
    free cycle, just at below-normal priority.
    """
    cores = physical_core_count()
    reserve = 2 if cores >= 4 else 1
    return max(1, min(workers, cores - reserve))


def worker_budget(
    file_count: int,
    heavy: int,
    physical_core_count: Callable[[], int] = physical_cores,
    cpu_count: Callable[[], int | None] = os.cpu_count,
) -> int:
    """Choose a pool size from queue shape and the measured workload."""
    # Measurements: five workers beat seven by 3.5% on 100k pure text and
    # used about 104 MiB less peak RSS; 8 is the memory/speed knee for about
    # 100 OCR files; 12 beats 6 by 14% for 1k OCR files on a
    # 6-core/12-thread host. RapidOCR uses about 300 MB per process, so the
    # logical-core pool is reserved for a large heavy queue. Interactive runs
    # apply their separate physical-core reservation below.
    if heavy >= 256:
        return min(12, cpu_count() or 12)
    elif heavy >= 16:
        cap = 8
    elif file_count >= 1000:
        cap = 5 if heavy == 0 else 6
    else:
        cap = 4
    # Pure light-file queues use the five-worker ceiling confirmed on the
    # 6-core host. Heavy OCR/document queues keep their measured caps;
    # interactive indexing applies its separate reserve below.
    light_io_overlap = heavy == 0 and file_count >= 1000
    return min(cap, physical_core_count() + int(light_io_overlap))


def default_workers(
    todo: Sequence[tuple[int, FileEntry]],
    physical_core_count: Callable[[], int] = physical_cores,
    cpu_count: Callable[[], int | None] = os.cpu_count,
) -> int:
    """Pool size from the workload, not from a constant."""
    heavy = sum(1 for _, entry in todo if entry.kind in HEAVY_KINDS)
    return worker_budget(len(todo), heavy, physical_core_count, cpu_count)


MAX_POOL_RESTARTS = 2


def _log_index_crash(config: IndexConfig, message: str) -> None:
    """Keep a durable, local reason for a worker crash.

    Windows Error Reporting keeps its own record, but it names the process and
    the faulting DLL, not the file or the indexing phase. This log answers the
    question a user actually asks: what was AutoFind doing when it died?
    """
    try:
        config.home.mkdir(parents=True, exist_ok=True)
        path = config.home / "index-crash.log"
        with path.open("a", encoding="utf-8") as out:
            out.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    except Exception:
        pass  # diagnostics must never stop indexing


def _extend_name_only_preview(
    preview: list[tuple[int, FileEntry]],
    source: Iterator[tuple[int, FileEntry]],
    *, max_entries: int = 4096, byte_budget: int = 2 * 1024**2,
) -> bool:
    """Prove the entire queue is metadata-only without an unbounded scan buffer.

    Every extra item, including the first disqualifier, stays in preview
    for the ordinary scheduler on failure. The caller has already selected
    its worker policy using the initial preview.
    """
    if any(entry.kind != "other" for _, entry in preview):
        return False

    def estimate(item: tuple[int, FileEntry]) -> int:
        position, entry = item
        # Include the payload and object overhead, not the physical file size.
        return (sys.getsizeof(item) + sys.getsizeof(position) + sys.getsizeof(entry)
                + sys.getsizeof(entry.path) + sys.getsizeof(entry.indexed_digest)
                + sys.getsizeof(entry.size) + sys.getsizeof(entry.mtime) + 32)

    remaining = byte_budget - sum(map(estimate, preview))
    while remaining > 0 and len(preview) <= max_entries:
        item = next(source, None)
        if item is None:
            return True
        preview.append(item)
        if item[1].kind != "other":
            break
        remaining -= estimate(item)
    return False


def _job_batches(
    pending: Iterable[tuple[int, FileEntry]],
    *, byte_budget: int | None = None,
) -> Iterator[tuple[Callable[..., Any], Any, list[tuple[int, FileEntry]]]]:
    """Split light files into batches and heavy files into separate jobs."""
    batch: list[tuple[int, FileEntry]] = []
    batch_bytes = 0
    weighted = byte_budget is not None or (
        os.environ.get("AUTOFIND_WEIGHTED_BATCHES", "0").strip().lower() in {"1", "true", "yes", "on"}
    )
    byte_budget = byte_budget or 2 * 1024 * 1024
    for position, entry in pending:
        if entry.kind == "image":
            if batch:
                yield _extract_batch_job, batch, batch
                batch = []
                batch_bytes = 0
            yield _extract_image_job, entry, [(position, entry)]
        elif entry.kind in HEAVY_KINDS:
            if batch:
                yield _extract_batch_job, batch, batch
                batch = []
                batch_bytes = 0
            # PDFs and office files use the document extractor. Keep each in
            # its own task for load balancing, but never send it to the image
            # decoder (which correctly reports it as undecodable).
            job = [(position, entry)]
            yield _extract_batch_job, job, job
        else:
            # Name-only records need no content extraction, regardless of
            # physical file size. All other file sizes estimate worker input
            # and IPC payload, not a hard bound on decompressed output/RSS.
            weight = 0 if not weighted or entry.kind == "other" else max(0, getattr(entry, "size", byte_budget))
            if weighted and batch and batch_bytes + weight > byte_budget:
                yield _extract_batch_job, batch, batch
                batch = []
                batch_bytes = 0
            batch.append((position, entry))
            batch_bytes += weight
            # A single large document still gets an entire job to itself;
            # never truncate or split the text/embedding of an individual file.
            if len(batch) >= 64 or (weighted and batch_bytes >= byte_budget):
                yield _extract_batch_job, batch, batch
                batch = []
                batch_bytes = 0
    if batch:
        yield _extract_batch_job, batch, batch


def _completed_jobs(
    pool: Any,
    pending: Iterable[tuple[int, FileEntry]],
    config: IndexConfig,
    capacity: int,
) -> Iterator[tuple[Future[Any], list[tuple[int, FileEntry]]]]:
    batches = iter(_job_batches(pending))
    futures: dict[Future[Any], list[tuple[int, FileEntry]]] = {}
    while True:
        while len(futures) < capacity:
            batch = next(batches, None)
            if batch is None:
                break
            extract, argument, jobs = batch
            futures[pool.submit(extract, argument, config)] = jobs
        if not futures:
            return
        completed, _ = wait(futures, return_when=FIRST_COMPLETED)
        for future in completed:
            yield future, futures.pop(future)


def _open_pool(
    config: IndexConfig,
    workers: int | None,
    stats: IndexStats | None = None,
    low_priority: bool = False,
    embedder_preference: str = "auto",
) -> ProcessPoolExecutor | ThreadPoolExecutor | None:
    """A process pool, or None when it cannot exist here.

    Spawn is the only choice on Windows and the safest one everywhere: the
    workers re-import this module, and the lazily-created embedder keeps each
    of them from paying for a model until a job actually needs one.
    """
    try:
        import multiprocessing

        count = workers if workers and workers > 0 else min(4, os.cpu_count() or 2)
        # With the native reader the file read runs without the GIL, so threads
        # overlap I/O without paying for spawn, pickling or a second copy of
        # every decoded document. AUTOFIND_NO_THREADS=1 forces processes (the
        # documented switch); AUTOFIND_THREAD_POOL=1 is the legacy opt-in that
        # actually turns threads on, and is still honoured.
        force_processes = os.environ.get("AUTOFIND_NO_THREADS") == "1"
        want_threads = os.environ.get("AUTOFIND_THREAD_POOL") == "1"
        if want_threads and not force_processes and _native_text() is not None:
            return ThreadPoolExecutor(
                max_workers=count,
                initializer=_worker_init,
                initargs=(config, low_priority, embedder_preference),
            )
        context = multiprocessing.get_context("spawn")
        return ProcessPoolExecutor(
            max_workers=count, mp_context=context,
            initializer=_worker_init,
            initargs=(config, low_priority, embedder_preference, True),
        )
    except Exception as exc:
        if stats is not None:
            stats.errors.append(("", f"pool unavailable: {type(exc).__name__}: {exc}"))
        return None
