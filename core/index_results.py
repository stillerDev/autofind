"""Typed outcomes at the file extraction to Store boundary."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

Outcome = Literal["success", "skip", "partial", "error"]
_SKIP_STATUSES = frozenset({"no-text", "undecodable", "same-content", "seen-image"})


@dataclass(slots=True)
class FileResult(Mapping[str, Any]):
    """Processing outcome plus the legacy payload consumed by Store adapters."""

    outcome: Outcome
    payload: dict[str, Any]
    error: str | None = None

    @classmethod
    def from_payload(cls, file_kind: str, payload: dict[str, Any]) -> FileResult:
        status = payload.get("status")
        if status in _SKIP_STATUSES:
            outcome: Outcome = "skip"
        elif file_kind == "image" and "text" in payload and not payload.get("ocr_text"):
            outcome = "partial"
        else:
            outcome = "success"
        return cls(outcome, payload)

    @classmethod
    def failed(cls, error: str) -> FileResult:
        return cls("error", {}, error)

    def __getitem__(self, key: str) -> Any:
        return self.payload[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.payload)

    def __len__(self) -> int:
        return len(self.payload)
