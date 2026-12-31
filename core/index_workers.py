"""Per-process runtime state for indexing workers."""

from __future__ import annotations

import os

from .config import IndexConfig
from .embed import get_embedder, get_visual_embedder
from .ocr import reset_fallbacks

_WORKER_CONFIG: IndexConfig | None = None
_WORKER_EMBEDDER = None
_WORKER_EMBEDDER_PREFERENCE = "auto"
_WORKER_EMBEDDER_MODEL_DIR = ""
_WORKER_VISUAL = None


def lower_priority() -> None:
    """Lower only the calling worker so foreground application work wins."""
    try:
        import ctypes

        # BELOW_NORMAL_PRIORITY_CLASS on Windows, nice on POSIX.
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.kernel32.SetPriorityClass(handle, 0x00004000)
    except Exception:
        try:
            nice = getattr(os, "nice", None)
            if nice is not None:
                nice(5)
        except Exception:
            pass


def worker_init(
    config: IndexConfig, low_priority: bool = False, embedder_preference: str = "auto",
    persistent_image_reader: bool = False,
) -> None:
    global _WORKER_CONFIG, _WORKER_EMBEDDER
    global _WORKER_EMBEDDER_MODEL_DIR, _WORKER_EMBEDDER_PREFERENCE
    _WORKER_CONFIG = config
    model_dir = str(config.model_dir)
    if (
        _WORKER_EMBEDDER_PREFERENCE != embedder_preference
        or _WORKER_EMBEDDER_MODEL_DIR != model_dir
    ):
        _WORKER_EMBEDDER = None
    _WORKER_EMBEDDER_PREFERENCE = embedder_preference
    _WORKER_EMBEDDER_MODEL_DIR = model_dir
    reset_fallbacks()
    if persistent_image_reader:
        from .index_image_dedupe import configure_worker_twin_reader

        configure_worker_twin_reader(config.db_path)
    # Runs in the child, so this lowers the extractor and nothing else.
    if low_priority:
        lower_priority()


def worker_embedder():
    global _WORKER_EMBEDDER
    if _WORKER_EMBEDDER is None:
        _WORKER_EMBEDDER = get_embedder(
            _WORKER_EMBEDDER_PREFERENCE, _WORKER_CONFIG.model_dir
        )
    return _WORKER_EMBEDDER


def worker_embedder_preference(embedder) -> str | None:
    """Select the same built-in backend in worker processes as the caller.

    Passing the embedder instance itself is not portable: static backends own
    memory maps and ONNX backends own sessions. Unknown implementations stay
    in-process rather than silently switching their model in a child.
    """
    name = str(getattr(embedder, "name", ""))
    if name == "hashing-384":
        return "hashing"
    if name == "static-e5":
        return "static"
    if name.startswith("e5-small"):
        return "e5"
    return None


def worker_visual():
    global _WORKER_VISUAL
    if _WORKER_VISUAL is None:
        _WORKER_VISUAL = get_visual_embedder(_WORKER_CONFIG.model_dir)
    return _WORKER_VISUAL
