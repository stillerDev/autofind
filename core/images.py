"""Screenshot discovery, preprocessing and visual features.

Pillow does the image work. Preprocessing exists because OCR on a dark-theme
screenshot with 11px text is where the layer usually breaks: invert dark
backgrounds, upscale small text, then hand a clean grayscale image to the
engine.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from .config import IndexConfig

try:  # Pillow >= 9.1
    RESAMPLE = Image.Resampling.LANCZOS
except AttributeError:  # pragma: no cover - old Pillow
    RESAMPLE = vars(Image)["LANCZOS"]

# One source of truth for the default: IndexConfig.thumb_size. Callers that
# have a config instance pass it explicitly (the indexer does); this constant
# is the fallback for direct callers.
THUMB_SIZE = IndexConfig.__dataclass_fields__["thumb_size"].default
DARK_THRESHOLD = 118
SMALL_TEXT_WIDTH = 1100
MAX_PIXELS = 20_000_000
_VISUAL_RGB_BORROW_MIN_PIXELS = 1_000_000
_PUBLIC_THUMBNAIL_MIN_PIXELS = 1_000_000
_HSV_TILE_MIN_PIXELS = 4_000_000
_HSV_TILE_PIXELS = 1_000_000


@dataclass(slots=True)
class ImageInfo:
    path: str
    width: int
    height: int
    size: int
    mtime: float
    sha256: bytes  # the raw 32-byte digest, as stored in the index


def default_image_roots() -> list[Path]:
    """Standard screenshot locations for the current OS."""
    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        pictures = home / "Pictures"
        candidates += [
            pictures / "Screenshots",
            pictures / "Screenshot",
            home / "OneDrive" / "Pictures" / "Screenshots",
            home / "Desktop",
            pictures,
        ]
    elif sys.platform == "darwin":
        candidates += [home / "Desktop", home / "Pictures"]
    else:
        candidates += [home / "Pictures", home / "Изображения", home / "Desktop"]
    return [path for path in candidates if path.is_dir()]


def _borrow_rgb_enabled() -> bool:
    return os.environ.get("AUTOFIND_BORROW_RGB_IMAGES", "0") == "1"


def _rgb_for_read(image: Image.Image) -> Image.Image:
    """Return existing RGB pixels only to callers that never mutate them."""
    if _borrow_rgb_enabled() and image.mode == "RGB":
        return image
    return image.convert("RGB")


def _shallow_rgb(image: Image.Image, *, borrow: bool | None = None) -> Image.Image | None:
    # Pillow's copy() creates a detached wrapper and copies its full core.
    # Callers must never write shared pixels: they can encode them or replace
    # the detached wrapper's core with a resized image.
    if not (_borrow_rgb_enabled() if borrow is None else borrow) or image.mode != "RGB":
        return None
    image.load()
    if getattr(image, "map", None) is not None:
        return None  # do not retain file-backed decoder mappings
    factory = getattr(image, "_new", None)
    if not callable(factory):
        return None
    try:
        shallow = factory(image.im)
    except (AttributeError, TypeError, ValueError):
        return None  # unsupported Pillow internals: use the established copy
    if not isinstance(shallow, Image.Image) or shallow is image or shallow.size != image.size:
        return None
    return shallow if shallow.mode == "RGB" else None

def load_image(path: str | Path) -> Image.Image | None:
    try:
        with Image.open(path) as handle:
            handle.load()
            shallow = _shallow_rgb(handle)
            return shallow if shallow is not None else handle.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def sha256_bytes(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def image_info(path: str | Path) -> ImageInfo | None:
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    image = load_image(path)
    if image is None:
        return None
    width, height = image.size
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return ImageInfo(str(Path(path).resolve()), width, height, stat.st_size, stat.st_mtime, digest.digest())


def preprocess_for_ocr(
    image: Image.Image,
    mode: str = "rgb",
    invert_dark: bool = True,
    upscale_small: bool = True,
) -> Image.Image:
    """Normalise a screenshot for the OCR engine.

    The two engines want opposite things. Windows OCR handles colour and dark
    themes natively and measurably degrades when fed grayscale with aggressive
    contrast (136 vs 162 characters on the same screenshot), so it gets the
    image as-is plus an upscale when the text is small. Tesseract expects dark
    text on a light background and does need the inversion.
    """
    # Keep the independent-copy contract for an unchanged RGB result.
    will_transform = (mode != "rgb" or image.width * image.height > MAX_PIXELS
                      or (upscale_small and image.width < SMALL_TEXT_WIDTH))
    working = _rgb_for_read(image) if will_transform else image.convert("RGB")
    if working.width * working.height > MAX_PIXELS:
        scale = (MAX_PIXELS / (working.width * working.height)) ** 0.5
        working = working.resize(
            (max(1, int(working.width * scale)), max(1, int(working.height * scale))), RESAMPLE
        )

    if upscale_small and working.width < SMALL_TEXT_WIDTH:
        factor = min(2.0, SMALL_TEXT_WIDTH / max(working.width, 1))
        working = working.resize((int(working.width * factor), int(working.height * factor)), RESAMPLE)

    if mode == "rgb":
        return working

    gray = working.convert("L")
    if invert_dark and float(np.asarray(gray).mean()) < DARK_THRESHOLD:
        gray = ImageOps.invert(gray)
    return ImageOps.autocontrast(gray, cutoff=1).convert("RGB")


def _public_rgb_thumbnail(image: Image.Image, limit: int) -> Image.Image | None:
    """Use non-mutating public resize for verified base RGB thumbnails.

    Pillow 12.0.0's thumbnail chooses the integer aspect ratio closest to the
    source, not simply round(width * scale). On a decoded base Image, draft
    does nothing and its final resize uses reducing_gap=2.0. Other versions,
    image subclasses/modes, invalid sizes and small inputs stay on the old
    copy/thumbnail path rather than assuming equivalent rounding or decoding.
    """
    if (getattr(Image, "__version__", None) != "12.0.0" or type(image) is not Image.Image or image.mode != "RGB"
            or type(limit) is not int or limit <= 0 or max(image.size) <= limit
            or image.width * image.height < _PUBLIC_THUMBNAIL_MIN_PIXELS
            or os.environ.get("AUTOFIND_PUBLIC_RGB_THUMBNAIL", "1") != "1"
            or _borrow_rgb_enabled()):
        return None
    aspect = image.width / image.height
    if image.width <= image.height:
        ideal = limit * aspect
        width = max(1, min((math.floor(ideal), math.ceil(ideal)), key=lambda n: abs(aspect - n / limit)))
        height = limit
    else:
        ideal = limit / aspect
        height = max(1, min((math.floor(ideal), math.ceil(ideal)),
                            key=lambda n: 0 if n == 0 else abs(aspect - limit / n)))
        width = limit
    return image.resize((width, height), RESAMPLE, reducing_gap=2.0)


def thumbnail_bytes(image: Image.Image, size: int | None = None, quality: int = 82) -> bytes:
    if size is None:
        size = IndexConfig().thumb_size  # honours a changed config default
    thumb = _public_rgb_thumbnail(image, size)
    if thumb is None:
        shallow = _shallow_rgb(image)
        thumb = shallow if shallow is not None else image.copy()
        thumb.thumbnail((size, size), RESAMPLE)
    buffer = io.BytesIO()
    thumb.convert("RGB").save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


# Pillow HSV samples are uint8. These tables implement exactly the uniform
# numpy.histogram bins over [0, 255], including 255 in the final bin.
_HUE_BINS = np.minimum(np.arange(256, dtype=np.intp) * 12 // 255, 11)
_SV_BINS = np.minimum(np.arange(256, dtype=np.intp) * 4 // 255, 3)


def _color_histogram(hsv: np.ndarray) -> np.ndarray:
    hue = np.bincount(_HUE_BINS[hsv[..., 0]].ravel(), minlength=12)
    sat = np.bincount(_SV_BINS[hsv[..., 1]].ravel(), minlength=4)
    val = np.bincount(_SV_BINS[hsv[..., 2]].ravel(), minlength=4)
    return np.concatenate([hue, sat, val]).astype(np.float32)


def _hsv_grid(image: Image.Image) -> np.ndarray:
    """Bound the full-resolution HSV core for large decoded RGB images.

    Pillow 12.0.0 LANCZOS resamples separably, horizontal then vertical, with
    an 8-bit intermediate. HSV conversion is pixel-local: resize horizontal
    strips independently to width 64, concatenate them, and perform the same
    vertical pass. Neither conversion nor convolution rounding changes.
    The optional memory profile trades a little CPU for the bounded core;
    other versions/modes and smaller images keep the established operation.
    """
    if (getattr(Image, "__version__", None) != "12.0.0"
            or type(image) is not Image.Image or image.mode != "RGB"
            or "transparency" in image.info or image.width < 256 or image.height <= 64
            or image.width * image.height < _HSV_TILE_MIN_PIXELS
            or os.environ.get("AUTOFIND_TILED_HSV", "0") != "1"):
        return np.asarray(image.convert("HSV").resize((64, 64), RESAMPLE), dtype=np.uint8)
    tile_rows = max(1, min(512, _HSV_TILE_PIXELS // image.width))
    if tile_rows * 2 >= image.height:
        return np.asarray(image.convert("HSV").resize((64, 64), RESAMPLE), dtype=np.uint8)
    with Image.new("HSV", (64, image.height)) as intermediate:
        for top in range(0, image.height, tile_rows):
            bottom = min(top + tile_rows, image.height)
            with image.crop((0, top, image.width, bottom)) as crop:
                with crop.convert("HSV") as hsv:
                    with hsv.resize((64, bottom - top), RESAMPLE) as horizontal:
                        intermediate.paste(horizontal, (0, top))
        return np.asarray(intermediate.resize((64, 64), RESAMPLE), dtype=np.uint8)


def visual_features(image: Image.Image) -> np.ndarray:
    """Layout-and-colour descriptor: coarse RGB grid, HSV histogram, edge density.

    Not semantic, but it makes "show me screenshots that look like this one"
    work without any model weights, which is the honest baseline until CLIP is
    bundled.
    """
    # The descriptor only performs non-mutating reads/conversions. A decoded
    # base RGB image already has exactly the required pixels; avoid a complete
    # second RGB core before the equally large HSV conversion. Other modes
    # and custom decoder images retain their established conversion path.
    if (type(image) is Image.Image and image.mode == "RGB"
            and image.width * image.height >= _VISUAL_RGB_BORROW_MIN_PIXELS):
        working = image
    else:
        working = _rgb_for_read(image)
    grid = working.resize((8, 8), RESAMPLE)
    grid_vector = (np.asarray(grid, dtype=np.float32) / 255.0).reshape(-1)

    hsv = _hsv_grid(working)
    histogram = _color_histogram(hsv)
    histogram /= max(histogram.sum(), 1.0)

    edges = _edge_grid(working)
    vector = np.concatenate([grid_vector, histogram, edges]).astype(np.float32)
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def _edge_grid(image: Image.Image, cells: int = 4) -> np.ndarray:
    gray = np.asarray(image.convert("L").resize((64, 64), RESAMPLE), dtype=np.float32)
    gy, gx = np.gradient(gray)
    magnitude = np.hypot(gx, gy)
    cell = 64 // cells
    density = np.zeros((cells, cells), dtype=np.float32)
    for row in range(cells):
        for col in range(cells):
            block = magnitude[row * cell:(row + 1) * cell, col * cell:(col + 1) * cell]
            density[row, col] = block.mean()
    density /= max(float(np.max(density)), 1e-6)
    return density.reshape(-1)
