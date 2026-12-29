#!/usr/bin/env python3
"""Draw scripts/icon.icns with Pillow (run with the build interpreter).

1024 canvas, macOS-style rounded square with transparent margins, a white sheet
and one line where a character is selected while being replaced.  Flat colours,
few details so it still reads at 32 px.  No Microsoft or Adobe artwork.

The master is drawn at 4x and downsampled with LANCZOS, so edges and glyphs are
not jagged.
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
OUT = HERE / "icon.icns"
SIZE = 1024
SS = 4                                   # supersampling factor
FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",
]


def font(size):
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def box4(box):
    return tuple(v * SS for v in box)


def main():
    im = Image.new("RGBA", (SIZE * SS, SIZE * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    # Rounded square with transparent margin (macOS icon grid: ~96 px at 1024).
    d.rounded_rectangle(box4((96, 96, SIZE - 96, SIZE - 96)),
                        radius=205 * SS, fill=(38, 106, 230, 255))

    # White paper sheet.
    d.rounded_rectangle(box4((240, 250, 784, 874)),
                        radius=44 * SS, fill=(255, 255, 255, 255))

    # A few text lines, flat dark grey.
    ink = (48, 56, 68)
    for rect in ((300, 330, 610, 366), (300, 650, 700, 686), (300, 720, 620, 756)):
        d.rounded_rectangle(box4(rect), radius=18 * SS, fill=(190, 199, 211))

    # The line being edited: two characters, the second selected in blue.
    char_font = font(150 * SS)
    d.text((302 * SS, 428 * SS), "改", font=char_font, fill=ink)

    selection = (472, 430, 636, 602)
    d.rounded_rectangle(box4(selection), radius=22 * SS, fill=(38, 106, 230))

    # Centre the glyph by its ink box, not the em box; the caret stands just outside.
    left, top, right, bottom = d.textbbox((0, 0), "字", font=char_font)
    x = (selection[0] + selection[2]) * SS / 2 - (left + right) / 2
    y = (selection[1] + selection[3]) * SS / 2 - (top + bottom) / 2
    d.text((x, y), "字", font=char_font, fill=(255, 255, 255))
    d.rounded_rectangle(box4((654, 442, 664, 590)), radius=5 * SS, fill=(38, 106, 230))

    def resized(size):
        return im.resize((size, size), Image.LANCZOS)

    resized(SIZE).save(OUT, format="ICNS", append_images=[
        resized(s) for s in (512, 256, 128, 64, 32)
    ])
    print(OUT)


if __name__ == "__main__":
    main()