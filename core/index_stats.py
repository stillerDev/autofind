"""Public per-run counters and timings for the indexing pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field


class SensitiveScanReport:
    """Keep the exact number of refusals without retaining unused path names."""

    __slots__ = ("_count", "_items", "_limit")

    def __init__(self, *, bounded: bool) -> None:
        self._count = 0
        self._items: list[tuple[str, str]] = []
        self._limit = 5 if bounded else None

    def append(self, item: tuple[str, str], /) -> None:
        self._count += 1
        if self._limit is None or len(self._items) < self._limit:
            self._items.append(item)

    def __len__(self) -> int:
        return self._count

    def examples(self) -> list[tuple[str, str]]:
        return self._items[:5]


@dataclass(slots=True)
class IndexStats:
    scanned: int = 0
    indexed: int = 0
    skipped: int = 0
    failed: int = 0
    chunks: int = 0
    images: int = 0
    symbols: int = 0
    duplicates: int = 0
    ocr_empty: int = 0
    rehashed: int = 0
    pruned: int = 0
    doc_dates: int = 0
    sensitive: int = 0
    sensitive_examples: list[tuple[str, str]] = field(default_factory=list)
    seconds: float = 0.0
    # Per-stage wall time: scan/decide/store measured in the main process,
    # sha/extract/chunk/embed/ocr/visual summed from each worker's own
    # stopwatch. This is how a slow run gets argued about with numbers
    # instead of vibes.
    timings: dict[str, float] = field(default_factory=dict)
    errors: list[tuple[str, str]] = field(default_factory=list)
    worker_restarts: int = 0
    integrity: str = ""

    @property
    def files_per_second(self) -> float:
        return self.indexed / self.seconds if self.seconds > 0 else 0.0

    def as_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "indexed": self.indexed,
            "skipped": self.skipped,
            "failed": self.failed,
            "chunks": self.chunks,
            "images": self.images,
            "symbols": self.symbols,
            "duplicates": self.duplicates,
            "ocr_empty": self.ocr_empty,
            "rehashed": self.rehashed,
            "pruned": self.pruned,
            "doc_dates": self.doc_dates,
            "sensitive": self.sensitive,
            "seconds": round(self.seconds, 2),
            "files_per_second": round(self.files_per_second, 1),
            "timings": {
                key: round(value, 2)
                for key, value in sorted(self.timings.items())
                if value > 0.01
            },
            "worker_restarts": self.worker_restarts,
            "integrity": self.integrity,
        }
