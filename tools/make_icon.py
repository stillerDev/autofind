"""Render AutoFind's selected Index brand mark for Windows and the web.

    python tools/make_icon.py

The three layers and search point match web/welcome-files.svg. The tray,
shortcut and window share this 512 px PNG and multi-resolution ICO.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 512
BACKGROUND = "#101113"
EDGE = "#34383D"
ACCENT = "#ABD1F6"
HIGHLIGHT = "#E6F3FF"
MID = "#55748D"


def draw(size: int = SIZE) -> Image.Image:
    # Draw at a supersampled size, then downsize with antialiasing so that
    # the small tray frames remain crisp and the tile has transparent edges.
    work = max(512, size * 2)
    image = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    canvas = ImageDraw.Draw(image)
    scale = work / 128
    def s(value: float) -> int:
        return round(value * scale)
    def poly(points: list[tuple[int, int]], color: str) -> None:
        canvas.polygon([(s(x), s(y)) for x, y in points], fill=color)
    canvas.rounded_rectangle((s(2), s(2), s(126), s(126)), radius=s(26), fill=BACKGROUND,
                             outline=EDGE, width=max(1, s(0.9)))
    poly([(64, 16), (108, 41), (64, 66), (20, 41)], HIGHLIGHT)
    poly([(20, 55), (64, 80), (108, 55), (108, 70), (64, 95), (20, 70)], ACCENT)
    poly([(20, 83), (64, 108), (108, 83), (108, 71), (64, 96), (20, 71)], MID)
    canvas.ellipse((s(89), s(22), s(103), s(36)), fill=ACCENT, outline=BACKGROUND, width=max(1, s(3)))
    return image.resize((size, size), Image.Resampling.LANCZOS)


def main() -> int:
    web = Path(__file__).resolve().parent.parent / "web"
    image = draw()
    image.save(web / "icon.png")
    image.save(web / "icon.ico", sizes=[(i, i) for i in (16, 24, 32, 48, 64, 128, 256)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
