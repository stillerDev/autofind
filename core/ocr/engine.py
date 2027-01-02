"""OCR engines.

Three tiers, and the order is the whole design:

1. **Windows OCR** — ships with the OS, ~10 ms per screenshot, but it only reads
   the scripts whose language packs are installed. Every installed pack is
   tried, not just the display language: on this machine `en-US` reads Russian
   as `npl'1BeT`, and the `ru` pack reads it correctly, for the same 10 ms.
2. **rapidocr PP-OCRv6 `multi`** — bundled with the package, 53 languages
   (all Latin-script languages, Japanese, Chinese), ~1 s per screenshot.
3. **rapidocr PP-OCRv5 script models** — Korean, Arabic, Cyrillic, Devanagari,
   Greek, Thai, Tamil, Telugu. Downloaded on first use (~8 MB each), then ~1 s.

Tiers 2 and 3 only run when the tier below could not read the image at all, so
the common case stays at 10 ms and a Korean screenshot costs two seconds instead
of being indexed as garbage. `script.looks_unread` is the gate — see there for
why it is measured rather than guessed.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from ..embed.devices import gpu_provider
from ..images import _shallow_rgb
from . import languages
from .script import CJK_TAGS


def _borrow_windows_rgb(image: Image.Image) -> Image.Image | None:
    """Detached wrapper for a verified, decoded base RGB image read by WinRT.

    Pillow save only encodes these pixels. The detached wrapper keeps its
    encoder state separate and the pinned Pillow build is covered by parity
    tests; all other runtimes and decoder subclasses use RGB conversion.
    """
    if (os.environ.get("AUTOFIND_BORROW_WINDOWS_OCR_RGB", "0") != "1"
            or getattr(Image, "__version__", None) != "12.0.0"
            or type(image) is not Image.Image or image.mode != "RGB"
            or "transparency" in image.info or image.width * image.height < 1_000_000):
        return None
    return _shallow_rgb(image, borrow=True)


@dataclass(slots=True)
class OcrResult:
    text: str
    engine: str
    confidence: float = 0.0
    lines: list[str] = field(default_factory=list)
    boxes: list[dict] = field(default_factory=list)  # [{text, x, y, w, h}]

    @property
    def word_count(self) -> int:
        return len(self.text.split())


class OcrEngine(Protocol):
    name: str
    preprocess_mode: str

    def available(self) -> bool: ...

    def recognize(self, image: Image.Image) -> OcrResult: ...


class WindowsOcr:
    """Windows.Media.Ocr through the winrt bindings."""

    name = "windows-ocr"
    preprocess_mode = "rgb"

    def __init__(self, language: str | None = None) -> None:
        self.language = language
        self._engine: Any = None
        self._error: str | None = None

    def available(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import winrt.windows.media.ocr  # noqa: F401
        except ImportError:
            return False
        return self._get_engine() is not None

    def _get_engine(self):
        if self._engine is not None or self._error is not None:
            return self._engine
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine as WinOcrEngine
        except ImportError as exc:
            self._error = str(exc)
            return None

        engine = None
        if self.language:
            try:
                engine = WinOcrEngine.try_create_from_language(Language(self.language))
            except Exception:
                engine = None
            if engine is None:
                # Do not fall back to the profile languages here: asking for `ja`
                # and silently getting `en-US` makes `available()` lie, and the
                # CJK router would then "retry" with the engine that already
                # failed.
                available = [item.language_tag for item in WinOcrEngine.available_recognizer_languages]
                self._error = f"no recogniser for {self.language}; available: {available}"
                return None
        if engine is None:
            try:
                engine = WinOcrEngine.try_create_from_user_profile_languages()
            except Exception as exc:
                self._error = str(exc)
                return None
        if engine is None:
            available = [item.language_tag for item in WinOcrEngine.available_recognizer_languages]
            self._error = f"no recogniser for profile languages; available: {available}"
            return None
        self._engine = engine
        try:
            self.language = engine.recognizer_language.language_tag
        except Exception:
            pass
        return engine

    def recognize(self, image: Image.Image) -> OcrResult:
        engine = self._get_engine()
        if engine is None:
            raise RuntimeError(f"windows-ocr unavailable: {self._error}")
        bitmap = _direct_ocr_bitmap(image)
        if bitmap is None:
            buffer = io.BytesIO()
            rgb = _borrow_windows_rgb(image)
            (rgb if rgb is not None else image.convert("RGB")).save(buffer, format="PNG")
            text, boxes = _run_async(_recognize_bytes(engine, buffer.getvalue()))
        else:
            with bitmap:
                text, boxes = _run_async(_read_bitmap(engine, bitmap))
        return self._result(text, boxes)

    def _recognize_shared_bitmap(self, bitmap) -> OcrResult:
        """Read an already prepared, caller-owned immutable WinRT bitmap."""
        engine = self._get_engine()
        if engine is None:
            raise RuntimeError(f"windows-ocr unavailable: {self._error}")
        text, boxes = _run_async(_read_bitmap(engine, bitmap))
        return self._result(text, boxes)

    def _result(self, text: str, boxes: list[dict]) -> OcrResult:
        lines = [line for line in text.splitlines() if line.strip()]
        return OcrResult(text=text.strip(), engine=self.name, confidence=0.0, lines=lines, boxes=boxes)


def windows_language_tags() -> list[str]:
    """Language packs with a Windows recogniser, most useful first."""
    if sys.platform != "win32":
        return []
    try:
        from winrt.windows.media.ocr import OcrEngine as WinOcrEngine
    except ImportError:
        return []
    try:
        tags = [item.language_tag for item in WinOcrEngine.available_recognizer_languages]
    except Exception:
        return []
    # The display language first: it is the one the user's own screenshots are
    # most likely to be in.
    try:
        from winrt.windows.media.ocr import OcrEngine as _Engine

        profile = _Engine.try_create_from_user_profile_languages()
        if profile is not None:
            preferred = profile.recognizer_language.language_tag
            tags.sort(key=lambda tag: (tag != preferred, tag))
    except Exception:
        tags.sort()
    return tags


def windows_engines(limit: int = 4) -> list[OcrEngine]:
    """One engine per installed language pack.

    Trying every pack costs about 10 ms each and is the cheapest way to widen
    coverage: a Russian screenshot on a Russian Windows should not be read by the
    English recogniser and then sent to a 1 s model to be fixed.
    """
    found: list[OcrEngine] = []
    for tag in windows_language_tags()[:limit]:
        engine = WindowsOcr(tag)
        if engine.available():
            found.append(engine)
    return found


def _direct_ocr_bitmap(image: Image.Image):
    """Match the Windows PNG decoder for ordinary opaque RGB screenshots.

    Leave metadata-bearing PNGs on the established decoder: profiles, EXIF
    and transparency can change its output. Never change which OCR engine,
    language, preprocessing or recognition settings the caller selected.
    """
    if (os.environ.get("AUTOFIND_DIRECT_WINDOWS_OCR", "0") != "1"
            or type(image) is not Image.Image or image.mode != "RGB" or image.info
            or not (0 < image.width <= 65536 and image.height > 0)):
        return None
    bitmap = None
    try:
        from winrt.windows.graphics.imaging import (
            BitmapAlphaMode,
            BitmapBufferAccessMode,
            BitmapPixelFormat,
            SoftwareBitmap,
        )

        width, height = image.size
        # The built-in 24-bit RGB PNG decoder produces straight BGRA8,
        # opaque alpha and 96 DPI. Fill the actual bitmap, not a second
        # full-size staging buffer. Lock and references close before await.
        bitmap = SoftwareBitmap(BitmapPixelFormat.BGRA8, width, height, BitmapAlphaMode.STRAIGHT)
        bitmap.dpi_x = bitmap.dpi_y = 96.0
        with bitmap.lock_buffer(BitmapBufferAccessMode.WRITE) as lock:
            plane = lock.get_plane_description(0)
            if (plane.width != width or plane.height != height or plane.stride != width * 4
                    or plane.start_index < 0):
                raise ValueError("unsupported bitmap layout")
            with lock.create_reference() as ref, memoryview(ref) as dest:
                if plane.start_index + height * plane.stride > dest.nbytes:
                    raise ValueError("incomplete bitmap buffer")
                # Keep temporary Pillow wrappers / packed bytes to a narrow strip.
                rows = max(1, 65536 // width)
                for top in range(0, height, rows):
                    bottom = min(height, top + rows)
                    with image.crop((0, top, width, bottom)) as strip, strip.convert("RGBA") as rgba:
                        dest[plane.start_index + top * plane.stride:
                             plane.start_index + bottom * plane.stride] = rgba.tobytes("raw", "BGRA")
        return bitmap
    except (ImportError, AttributeError, BufferError, OSError, TypeError, ValueError, RuntimeError):
        # Older projections may lack a writable memoryview. Preserve OCR.
        if bitmap is not None:
            bitmap.close()
        return None


async def _recognize_bytes(engine, png: bytes) -> tuple[str, list[dict]]:
    """Returns (text, boxes) where boxes = [{text, x, y, w, h}] per line."""
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    try:
        writer.write_bytes(png)
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        with bitmap:
            return await _read_bitmap(engine, bitmap)
    finally:
        # WinRT stream/writer are COM objects: without an explicit close the
        # PNG buffer stays pinned until the GC gets around to it, and a folder
        # of screenshots leaks one buffer per page.
        for resource in (writer, stream):
            try:
                resource.close()
            except Exception:
                pass


async def _read_bitmap(engine, bitmap) -> tuple[str, list[dict]]:
    result = await engine.recognize_async(bitmap)
    text = result.text
    boxes = []
    for line in result.lines:
        if not line.words:
            continue
        first = line.words[0].bounding_rect
        last = line.words[-1].bounding_rect
        # Line bounding rect: union of first and last word rects
        x = min(first.x, last.x)
        y = min(first.y, last.y)
        w = max(first.x + first.width, last.x + last.width) - x
        h = max(first.y + first.height, last.y + last.height) - y
        boxes.append({"text": line.text, "x": int(x), "y": int(y),
                       "w": int(w), "h": int(h)})
    return text, boxes


def _run_async(coroutine):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    # Called from a thread that already owns a loop: run in a private one.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


# ----------------------------------------------------------------- rapidocr


def _rapid_models_dir() -> Path | None:
    try:
        import rapidocr
    except ImportError:
        return None
    return Path(rapidocr.__file__).resolve().parent / "models"


def downloaded_models() -> set[str]:
    """Recognition models already on disk.

    `multi` is the PP-OCRv6 model that ships inside the wheel. The script models
    are 8 MB downloads, so they are reported only once they exist — the boot
    screen must not promise a language that would take ten seconds and a network
    round trip to honour.
    """
    directory = _rapid_models_dir()
    if directory is None:
        return set()
    found: set[str] = set()
    try:
        names = [path.name.lower() for path in directory.glob("*rec*.onnx")]
    except OSError:
        return set()
    for name in names:
        if name.startswith(("pp-ocrv6_rec", "multi_")):
            found.add("multi")
        for model in languages.MODELS:
            if model != "multi" and name.startswith(f"{model}_"):
                found.add(model)
    # `en` and `ch` share the multi model; a bare v5 Chinese model also reads
    # Latin text well enough to count as `multi` coverage.
    if any(name.startswith("ch_pp-ocrv5_rec") for name in names):
        found.add("multi")
    return found


class RapidOcrMulti:
    """rapidocr 3.x with a per-script recognition model.

    The default (`multi`) is PP-OCRv6 and reads 53 languages including Japanese
    and Chinese. Everything else asks for a PP-OCRv5 model by name; rapidocr
    downloads it on first construction.
    """

    name = "rapidocr"
    preprocess_mode = "rgb"

    def __init__(
        self,
        lang: str = "multi",
        model_dir: Path | None = None,
        require_downloaded: bool = True,
    ) -> None:
        self.lang = lang
        self.model_dir = model_dir
        self.require_downloaded = require_downloaded
        self._engine: Any = None
        self._error: str | None = None
        self._lock = threading.Lock()

    @property
    def label(self) -> str:
        return f"{self.name}:{self.lang}"

    def available(self) -> bool:
        # A misspelled `--ocr-lang` used to pass this check and fail only on the
        # first image, after rapidocr had tried to download a model that does
        # not exist. Validate the name and require script models to be on disk;
        # `multi` ships inside the wheel and needs no download.
        if self.lang not in languages.MODELS:
            return False
        try:
            import rapidocr  # noqa: F401
        except ImportError:
            return False
        if (
            self.require_downloaded
            and self.lang != "multi"
            and self.lang not in downloaded_models()
        ):
            return False
        return self._error is None

    def _params(self, gpu: bool):
        from rapidocr import ModelType, OCRVersion

        params: dict = {"Global.log_level": "warning"}
        if gpu:
            provider = gpu_provider()
            if provider == "CUDAExecutionProvider":
                params["EngineConfig.onnxruntime.use_cuda"] = True
            elif provider == "DmlExecutionProvider":
                params["EngineConfig.onnxruntime.use_dml"] = True
        if self.lang != "multi":
            params.update(
                {
                    "Rec.lang_type": self.lang,
                    "Rec.ocr_version": OCRVersion.PPOCRV5,
                    "Rec.model_type": ModelType.MOBILE,
                }
            )
        if self.model_dir is not None:
            params["Global.model_root_dir"] = str(self.model_dir)
        return params or None

    @staticmethod
    def _warm(engine) -> None:
        """Run one blank image so every lazy det/cls/rec session actually builds.

        rapidocr creates its onnxruntime sessions on the first call, not in the
        constructor, so an engine object that "built" fine can still explode on
        the real first image when the GPU provider does not cooperate. Warming
        on a blank tile costs one small inference and moves that explosion here,
        where a CPU rebuild is one `except` away.
        """
        import numpy as np

        engine(np.full((64, 64, 3), 255, dtype=np.uint8))

    def _build(self):
        from rapidocr import RapidOCR

        if gpu_provider() is None:
            return RapidOCR(params=self._params(False))
        # The GPU tier: try it, prove it with one warmup inference, and fall
        # back to the CPU engine rather than failing the whole index over it.
        try:
            engine = RapidOCR(params=self._params(True))
            self._warm(engine)
            return engine
        except Exception:
            pass
        return RapidOCR(params=self._params(False))

    def recognize(self, image: Image.Image) -> OcrResult:
        if self._engine is None:
            # The indexer shares one engine across workers; without the lock
            # two of them build (and warm) a full session at the same time.
            with self._lock:
                if self._engine is None:
                    try:
                        self._engine = self._build()
                    except Exception as exc:
                        self._error = str(exc)
                        raise RuntimeError(f"rapidocr:{self.lang} unavailable: {exc}") from exc
        import numpy as np

        output = self._engine(np.asarray(image.convert("RGB")))
        lines = list(output.txts or [])
        scores = [float(score) for score in (output.scores or [])]
        confidence = sum(scores) / len(scores) if scores else 0.0
        return OcrResult(
            text="\n".join(lines), engine=self.label, confidence=confidence, lines=lines
        )


class RapidOcr:
    """The older `rapidocr_onnxruntime` package: Chinese + Latin only.

    Kept as the last resort for machines that have the old wheel and not the new
    one. It is slower and reads less than `RapidOcrMulti`, so it never wins a
    tie.
    """

    name = "rapidocr-legacy"
    preprocess_mode = "rgb"

    def __init__(self, rec_model: str | None = None, rec_keys: str | None = None) -> None:
        self.rec_model = rec_model
        self.rec_keys = rec_keys
        self._engine: Any = None
        self._lock = threading.Lock()

    def available(self) -> bool:
        try:
            from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        except ImportError:
            return False
        return True

    def _build(self):
        from rapidocr_onnxruntime import RapidOCR

        if self.rec_model:
            params = {"Rec.model_path": self.rec_model}
            if self.rec_keys:
                params["Rec.rec_keys_path"] = self.rec_keys
            try:
                return RapidOCR(params=params)
            except Exception:
                pass  # a broken custom model must not disable OCR entirely
        return RapidOCR()

    def recognize(self, image: Image.Image) -> OcrResult:
        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    self._engine = self._build()
        import numpy as np

        result, _ = self._engine(np.asarray(image.convert("RGB")))
        lines = [item[1] for item in (result or [])]
        scores = [float(item[2]) for item in (result or [])]
        confidence = sum(scores) / len(scores) if scores else 0.0
        return OcrResult(text="\n".join(lines), engine=self.name, confidence=confidence, lines=lines)


class TesseractCli:
    name = "tesseract-cli"
    preprocess_mode = "gray"

    def __init__(self, languages: str = "rus+eng") -> None:
        self.languages = languages
        self._exe: str | None = None

    def available(self) -> bool:
        # Resolve once and reuse: `which` may find an executable through PATH
        # that the literal subprocess name would not (a different PATH in a
        # detached server, or a renamed install).
        self._exe = shutil.which("tesseract")
        return self._exe is not None

    def recognize(self, image: Image.Image) -> OcrResult:
        if self._exe is None:
            self._exe = shutil.which("tesseract")
        if self._exe is None:
            raise RuntimeError("tesseract-cli unavailable: tesseract not on PATH")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        process = subprocess.run(
            [self._exe, "stdin", "stdout", "-l", self.languages, "--psm", "3"],
            input=buffer.getvalue(),
            capture_output=True,
            timeout=120,
        )
        text = process.stdout.decode("utf-8", errors="replace").strip()
        lines = [line for line in text.splitlines() if line.strip()]
        return OcrResult(text=text, engine=self.name, lines=lines)


class PyTesseractOcr:
    name = "pytesseract"
    preprocess_mode = "gray"

    def __init__(self, languages: str = "rus+eng") -> None:
        self.languages = languages

    def available(self) -> bool:
        try:
            import pytesseract  # noqa: F401
        except ImportError:
            return False
        return shutil.which("tesseract") is not None

    def recognize(self, image: Image.Image) -> OcrResult:
        import pytesseract

        text = pytesseract.image_to_string(image, lang=self.languages)
        lines = [line for line in text.splitlines() if line.strip()]
        return OcrResult(text=text.strip(), engine=self.name, lines=lines)


FACTORIES = (
    (WindowsOcr, False),
    (TesseractCli, True),
    (PyTesseractOcr, True),
    (RapidOcrMulti, False),
    (RapidOcr, False),
)


def available_engines(languages_hint: str = "rus+eng") -> list[OcrEngine]:
    found: list[OcrEngine] = []
    for factory, takes_languages in FACTORIES:
        try:
            engine = factory(languages_hint) if takes_languages else factory()
            if engine.available():
                found.append(engine)
        except Exception:
            continue
    # Indra joins the list when its pack is on disk. The import is lazy so
    # this module stays out of a cold one-shot CLI process's numpy import.
    try:
        from .indra import IndraEngine

        indra_engine: OcrEngine = IndraEngine()
        if indra_engine.available():
            found.append(indra_engine)
    except Exception:
        pass
    return found


def primary_engines(languages_hint: str = "rus+eng") -> list[OcrEngine]:
    """The fast tier: every installed Windows pack, then Tesseract if present."""
    found: list[OcrEngine] = windows_engines()
    for factory in (TesseractCli, PyTesseractOcr):
        try:
            engine = factory(languages_hint)
            if engine.available():
                found.append(engine)
        except Exception:
            continue
    if found:
        return found
    # No OS recogniser: the bundled model is the only thing left, and it is
    # still better than refusing to read the screenshot.
    multi = RapidOcrMulti("multi")
    if multi.available():
        found.append(multi)
    legacy = RapidOcr()
    if legacy.available():
        found.append(legacy)
    return found


def fallback_engines(
    skip: set[str] | None = None, limit: int = 4, allow_download: bool = False
) -> list[OcrEngine]:
    """The slow tier: bundled multi model first, then per-script models.

    Models that are not on disk yet are skipped by default: including them means
    a download in the middle of an index run. An explicit caller can pass
    ``allow_download=True`` for an on-demand pass; that never happens implicitly.
    """
    skip = skip or set()
    installed = set(downloaded_models())
    found: list[OcrEngine] = []
    # Indra first: it is the accurate tier, and the only one here that reads
    # RTL and vertical CJK well. Like the script models, its pack must be on
    # disk — an index run never starts a download by surprise.
    try:
        from .indra import IndraEngine

        indra_engine: OcrEngine = IndraEngine()
        if indra_engine.available() and indra_engine.name not in skip and len(found) < limit:
            found.append(indra_engine)
            skip.add(indra_engine.name)
    except Exception:
        pass

    def add(model: str, download: bool = False) -> None:
        if model in skip or len(found) >= limit:
            return
        if model not in installed and not download:
            return
        engine = RapidOcrMulti(model, require_downloaded=not download)
        if engine.available():
            found.append(engine)
            skip.add(model)

    add("multi")
    covered = set()
    for tag in windows_language_tags():
        language = languages.for_tag(tag)
        if language is not None:
            covered.add(language.model)
    for model in languages.MODELS:
        if model == "multi" or model in covered:
            continue
        if model in installed:
            add(model)
    if allow_download:
        # On-demand pass only: an index run must never start a surprise download.
        for model in languages.MODELS:
            if model == "multi" or model in covered:
                continue
            add(model, download=True)
    if len(found) < 2:
        legacy = RapidOcr()
        if legacy.available():
            found.append(legacy)
    return found


def script_engine(model: str) -> OcrEngine | None:
    """One named model, for `--ocr-lang korean` and for tests."""
    engine = RapidOcrMulti(model)
    return engine if engine.available() else None


def cjk_engines(rec_model: str | None = None, rec_keys: str | None = None) -> list[OcrEngine]:
    """Engines that can read Chinese, Japanese or Korean, best first."""
    found: list[OcrEngine] = []
    if sys.platform == "win32":
        for tag in CJK_TAGS:
            engine = WindowsOcr(tag)
            if engine.available():
                found.append(engine)
                break
    try:
        from .indra import IndraEngine

        indra_engine: OcrEngine = IndraEngine()
        if indra_engine.available():
            found.append(indra_engine)
    except Exception:
        pass
    multi = RapidOcrMulti("multi")
    if multi.available():
        found.append(multi)
    korean = RapidOcrMulti("korean")
    if "korean" in downloaded_models() and korean.available():
        found.append(korean)
    legacy = RapidOcr(rec_model, rec_keys)
    if legacy.available():
        found.append(legacy)
    tesseract = TesseractCli("chi_sim+jpn+kor+eng")
    if tesseract.available():
        found.append(tesseract)
    return found


def coverage() -> dict:
    """What can be read on this machine, and by what."""
    models = set(downloaded_models())
    packs = windows_language_tags()
    readable = languages.greeting_pool(models)
    # greeting_pool falls back to English when nothing is installed so the boot
    # screen always has a greeting; make coverage agree with that list instead
    # of reporting a language whose model is missing.
    models.update(language.model for language in readable if language.model is not None)
    return {
        "windows": packs,
        "models": sorted(models),
        "languages": [
            {
                "tag": language.tag,
                "name": language.name,
                "hello": language.hello,
                "model": language.model,
            }
            for language in readable
        ],
        "total": len(readable),
    }


def cjk_coverage() -> dict:
    """Which scripts CJK OCR can actually handle on this machine."""
    engines = cjk_engines()
    scripts = set()
    for engine in engines:
        if isinstance(engine, WindowsOcr):
            tag = (engine.language or "").lower()
            if tag.startswith("zh"):
                scripts.update({"chinese"})
            elif tag.startswith("ja"):
                scripts.update({"japanese", "chinese"})
            elif tag.startswith("ko"):
                scripts.update({"korean"})
        elif isinstance(engine, RapidOcrMulti):
            if engine.lang == "multi":
                scripts.update({"chinese", "japanese"})
            elif engine.lang == "korean":
                scripts.add("korean")
        elif isinstance(engine, (RapidOcr, TesseractCli)):
            scripts.update({"chinese", "japanese", "korean"})
    return {
        "engines": [
            engine.name
            + (f":{engine.language}" if isinstance(engine, WindowsOcr) else "")
            + (f":{engine.lang}" if isinstance(engine, RapidOcrMulti) else "")
            for engine in engines
        ],
        "scripts": sorted(scripts),
    }


def get_engine(preferred: str | None = None, languages_hint: str = "rus+eng") -> OcrEngine | None:
    engines = available_engines(languages_hint)
    if preferred:
        for engine in engines:
            if engine.name == preferred or getattr(engine, "label", "") == preferred:
                return engine
    return engines[0] if engines else None
