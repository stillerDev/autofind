"""PDF extraction.

PyMuPDF is used when installed — an order of magnitude faster than pypdf, and
its text layer knows about more encodings. Without it pypdf takes over, and
without either a minimal fallback walks Flate streams and pulls strings out of
text operators: it handles simple text PDFs and returns '' for scanned or
CID-font documents, where OCR is the honest answer anyway.

Scanned PDFs: a document whose whole text layer is thinner than
SCANNED_TEXT_CHARS has no real text to search — it is pages of pixels with a
stamped page number at best. When OCR is enabled the pages are rendered to
bitmaps and read through the same OCR chain as screenshots (Windows packs
first, Indra/rapidocr behind it). This mirrors Kensaku's `pdf.rs`: same
threshold, the same per-engine page caps, the same text budget, and the same
"[Scanned PDF: image only]" marker that keeps the file indexed and the reason
visible in the UI. Page caps exist because a timed-out or stalled extraction
is retried by the watcher — a cap too high would retry forever.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import re
import threading
import zlib
from pathlib import Path
from types import ModuleType
from typing import Any

from ..config import MAX_FILE_BYTES
from .prefix import read_prefix

STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
PIECE_RE = re.compile(rb"\((?:[^()\\]|\\.)*\)|<[0-9A-Fa-f\s]*>|T\*|Td|TD|Tj|TJ|ET")
ESCAPES = {
    b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f",
    b"(": b"(", b")": b")", b"\\": b"\\",
}

# Fewer than this many characters of real text across the whole document means
# scanned pages (a scanner banner or a stamped page number is why this is not
# "exactly empty").
SCANNED_TEXT_CHARS = 50

# A single page is never rendered above this many pixels, so a hostile PDF
# cannot allocate an unbounded buffer (the same budget Kensaku's pdf_image.rs
# applies to embedded images).
MAX_PAGE_PIXELS = 50_000_000

# What the UI shows when the pages could not be read: not silently empty.
SCANNED_MARKER = "[Scanned PDF: image only]"

_TRUNCATION_NOTE = "\n... [content truncated at limit]"

# The regex fallback scans raw bytes; a hostile 10 GB PDF must not be loaded
# whole just to look for a handful of text operators.
MAX_PDF_FALLBACK_BYTES = 8 * 1024 * 1024

# OCR pages per document, by the engine that will actually read them: a warm
# Windows pack costs ~10 ms a page, Indra ~1 s, rapidocr/tesseract ~1 s. The
# caps keep one PDF inside the extraction time budget the indexer tolerates.
_PAGES_PER_ENGINE = (
    ("indra", 10),
    ("windows-ocr", 20),
)
_DEFAULT_OCR_PAGES = 6


def _ocr_page_cap() -> int:
    """The page cap of the first engine that can run here, read once per
    scanned document (availability checks are cheap, sessions are not)."""
    try:
        from ..ocr.engine import available_engines

        engines = available_engines()
        name = engines[0].name if engines else ""
    except Exception:
        name = ""
    for prefix, cap in _PAGES_PER_ENGINE:
        if name.startswith(prefix):
            return cap
    return _DEFAULT_OCR_PAGES


def _render_page(page, zoom: float):
    """Page → PIL image under the pixel cap, largest zoom first: OCR quality
    is bought with pixels, so the cap only ever shrinks the zoom."""
    import pymupdf

    rect = page.rect
    scale = min(zoom, (MAX_PAGE_PIXELS / max(rect.width * rect.height, 1.0)) ** 0.5)
    scale = max(scale, 0.01)  # floor only against degenerate zero-zoom
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    from PIL import Image

    size = (pixmap.width, pixmap.height)
    if os.environ.get("AUTOFIND_BOUNDED_PDF_OCR", "0") == "1":
        # Public PyMuPDF buffer view avoids a full intermediate Python bytes
        # object. Pillow's frombytes copies into its own frame synchronously;
        # the view and pixmap need not outlive this call.
        samples = None
        try:
            samples = pixmap.samples_mv
            if isinstance(samples, memoryview):
                # Pillow's bytes-only type hint lags its raw buffer decoder.
                return Image.frombytes("RGB", size, samples)  # type: ignore[arg-type]
        except (AttributeError, TypeError, BufferError, ValueError):
            pass  # Older PyMuPDF/Pillow combinations retain the bytes path.
        # Do not release samples_mv explicitly: PyMuPDF owns and releases
        # this view with the pixmap. Pillow has already copied the pixels.
    return Image.frombytes("RGB", size, pixmap.samples)


def _ocr_scanned(document, max_bytes: int) -> tuple[str, bool]:
    """Render and read pages one at a time, in page order.

    Returns (text, unavailable). One page in memory at a time — decoding the
    whole document first held gigabytes before any OCR ran in the port this
    mirrors. `unavailable` tells the caller the engine could not run at all,
    which is worth a retry, unlike merely finding no words.
    """
    collected: list[str] = []
    size = 0
    unavailable = False
    cap = _ocr_page_cap()
    rendered = 0
    release_page = os.environ.get("AUTOFIND_BOUNDED_PDF_OCR", "0") == "1"
    # The MuPDF store is process-global. Only retire its image cache inside
    # a dedicated spawned extraction worker on that worker's main thread.
    shrink_store = (release_page and multiprocessing.parent_process() is not None
                    and threading.current_thread() is threading.main_thread())
    for page in document:
        if rendered >= cap or size >= max_bytes or unavailable:
            break
        try:
            image = _render_page(page, 3.0)  # ~216 dpi before the cap
        except Exception:
            continue  # one undecodable page is not a dead document
        rendered += 1
        try:
            from ..ocr import OcrUnavailable, ocr_page

            result = ocr_page(image)
        except OcrUnavailable:
            unavailable = True
            break
        except Exception:
            continue
        finally:
            # Drop this frame before the next page's pixmap and RGB buffer
            # allocate. The OCR result retains text/boxes, not the image.
            if release_page:
                del image
            if shrink_store:
                try:
                    import pymupdf
                    pymupdf.TOOLS.store_shrink(100)
                except Exception:
                    pass  # Cache eviction is optional, never affects text.
        text = result.text.strip()
        if text:
            collected.append(text)
            size += len(text) + 2
    if unavailable:
        return "", True
    return "\n\n".join(collected), False



def _bounded_pdf_text(document, limit: int) -> tuple[str, int]:
    """Keep the same text prefix while still visiting every page.

    The full character count is needed both for scanned-PDF detection and
    the truncation marker. Keeping at least that scanned threshold ensures
    small text layers remain intact when OCR is attempted.
    """
    retain = max(limit, SCANNED_TEXT_CHARS)
    parts: list[str] = []
    total = 0
    for page in document:
        text = page.get_text("text")
        clean = text.strip() if text else ""
        if not clean:
            continue
        if total:
            if total < retain:
                parts.append("\n")
            total += 1
        if total < retain:
            parts.append(clean[:retain - total])
        total += len(clean)
    return "".join(parts), total


def extract_pdf(path: str | Path, max_bytes: int = MAX_FILE_BYTES, ocr: bool = True) -> str:
    pymupdf: ModuleType | None
    try:
        import pymupdf  # type: ignore
    except ImportError:
        pymupdf = None

    partial = ""
    if pymupdf is not None:
        try:
            with pymupdf.open(str(path)) as document:
                page_count = len(document)
                bounded = os.environ.get("AUTOFIND_BOUNDED_PDF_TEXT", "0") == "1" and max_bytes >= 0
                if bounded:
                    full_text, full_length = _bounded_pdf_text(document, max_bytes)
                else:
                    pages: list[str] = []
                    for page in document:
                        text = page.get_text("text")
                        if text and text.strip():
                            pages.append(text.strip())
                    full_text = "\n".join(pages)
                    full_length = len(full_text)
                partial = full_text

                scanned = page_count > 0 and full_length < SCANNED_TEXT_CHARS
                try:
                    if scanned and ocr:
                        ocr_text, unavailable = _ocr_scanned(document, max_bytes)
                        if unavailable:
                            full_text = SCANNED_MARKER if not full_text.strip() else full_text
                        elif ocr_text:
                            full_text = (
                                ocr_text if not full_text.strip()
                                else f"{full_text}\n\n{ocr_text}"
                            )
                        elif not full_text.strip():
                            full_text = SCANNED_MARKER
                    elif scanned and not full_text.strip():
                        # OCR is off: keep the file indexed with an honest marker
                        # instead of dropping it as "no text".
                        full_text = SCANNED_MARKER
                except Exception as exc:
                    # A late OCR failure must not throw away the text layer (or
                    # the scanned marker) that was already assembled.
                    logging.getLogger(__name__).debug(
                        "scanned-page OCR failed: %s: %s", type(exc).__name__, exc
                    )
                partial = full_text
                if len(full_text) > max_bytes or (bounded and not scanned and full_length > max_bytes):
                    full_text = full_text[:max_bytes] + _TRUNCATION_NOTE
                partial = full_text
                if full_text.strip():
                    return full_text
        except Exception:
            pass

    pdf_reader_class: Any
    try:
        from pypdf import PdfReader as reader_class  # type: ignore

        pdf_reader_class = reader_class
    except ImportError:
        pdf_reader_class = None

    if pdf_reader_class is not None:
        try:
            reader = pdf_reader_class(str(path))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            if text.strip():
                return text
        except Exception:
            pass

    # PyMuPDF may have built text (including the scanned marker) before a late
    # error: keep it instead of silently dropping the file's search surface.
    if partial.strip():
        return partial

    try:
        data = read_prefix(path, min(int(max_bytes), MAX_PDF_FALLBACK_BYTES))
    except OSError:
        return ""
    return _minimal_text(data)


def _minimal_text(data: bytes) -> str:
    blocks: list[str] = []
    for match in STREAM_RE.finditer(data):
        content = _inflate(match.group(1))
        if b"Tj" not in content and b"TJ" not in content:
            continue
        block = _content_text(content)
        if block:
            blocks.append(block)
    return "\n".join(blocks).strip()


def _inflate(raw: bytes) -> bytes:
    for candidate in (raw, raw.strip(), raw.lstrip(b"\r\n")):
        try:
            return zlib.decompress(candidate)
        except zlib.error:
            continue
    try:
        return zlib.decompressobj().decompress(raw)
    except zlib.error:
        return raw


def _content_text(content: bytes) -> str:
    out: list[str] = []
    blocks: list[str] = []
    large = len(content) >= 1024 * 1024 and os.environ.get("AUTOFIND_STREAM_PDF_FALLBACK") == "1"
    # Large streams can hold millions of tiny operators. Keep only a
    # bounded group of decoded pieces instead of the full findall byte list
    # and full decoded string list. Keep the existing fast small-stream path.
    pieces = (
        (match.group(0) for match in PIECE_RE.finditer(content))
        if large else PIECE_RE.findall(content)
    )
    for piece in pieces:
        if piece in (b"Td", b"TD", b"T*", b"ET"):
            out.append("\n")
        elif piece.startswith(b"("):
            out.append(_decode_literal(piece[1:-1]))
        elif piece.startswith(b"<"):
            hex_body = re.sub(rb"\s", b"", piece[1:-1])
            if len(hex_body) % 2:
                hex_body += b"0"
            try:
                out.append(bytes.fromhex(hex_body.decode("ascii")).decode("latin-1"))
            except ValueError:
                continue
        if large and len(out) >= 1024:
            blocks.append("".join(out))
            out.clear()
    if blocks:
        blocks.append("".join(out))
        text = "".join(blocks)
        blocks.clear()
        out.clear()
    else:
        text = "".join(out)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


_OCTAL_ESCAPE = re.compile(rb"[0-7]{1,3}")


def _decode_literal(raw: bytes) -> str:
    # Most PDF literals have no escapes. Decode the same bytes directly, and
    # copy long ordinary runs in C instead of appending one byte at a time.
    if b"\\" not in raw:
        return raw.decode("utf-8", errors="replace")
    result = bytearray()
    index = 0
    while index < len(raw):
        if raw[index] != 92:  # backslash
            slash = raw.find(b"\\", index + 1)
            if slash < 0:
                result.extend(raw[index:])
                break
            result.extend(raw[index:slash])
            index = slash
        nxt = raw[index + 1:index + 2]
        if nxt in ESCAPES:
            result += ESCAPES[nxt]
            index += 2
        elif nxt.isdigit():
            octal = _OCTAL_ESCAPE.match(raw, index + 1, index + 4)
            result.append(int(octal.group(0), 8) & 0xFF if octal else 32)
            index += 1 + (len(octal.group(0)) if octal else 1)
        else:
            index += 2
    return result.decode("utf-8", errors="replace")
