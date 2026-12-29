"""Page-by-page pixel comparison of two PDFs (the acceptance check).

Used by tests/compare_pages.py and by the server's /save.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pymupdf
from PIL import Image, ImageChops


@dataclass
class Comparison:
    page_counts: tuple[int, int]
    changed: list[int] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)     # one per changed page

    @property
    def same_page_count(self) -> bool:
        return self.page_counts[0] == self.page_counts[1]

    def matches(self, expect: list[int]) -> bool:
        return self.same_page_count and self.changed == sorted(set(expect))

    def within(self, must: list[int], may: list[int]) -> bool:
        """Every page in must changed, and nothing outside may did."""
        return self.same_page_count and set(must) <= set(self.changed) <= set(may) | set(must)


def _render(page, dpi):
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    return Image.frombytes("L", (pix.width, pix.height), pix.samples)


def compare(a: str, b: str, dpi: int = 72, threshold: int = 0) -> Comparison:
    """A pixel counts as changed when grey levels differ by more than threshold.
    Bounding boxes are reported in points (72 dpi)."""
    da, db = pymupdf.open(a), pymupdf.open(b)
    c = Comparison((da.page_count, db.page_count))
    for i in range(max(da.page_count, db.page_count)):
        if i >= da.page_count or i >= db.page_count:
            c.lines.append(f"page {i}: only in {a if i < da.page_count else b}")
            c.changed.append(i)
            continue
        ia, ib = _render(da[i], dpi), _render(db[i], dpi)
        if ia.size != ib.size:
            c.lines.append(f"page {i}: SIZE DIFF {ia.size} vs {ib.size}")
            c.changed.append(i)
            continue
        box = ImageChops.difference(ia, ib).point(lambda v: 255 if v > threshold else 0).getbbox()
        if box:
            s = 72 / dpi
            c.lines.append(f"page {i}: changed, bbox(pt)={tuple(round(v * s, 1) for v in box)}")
            c.changed.append(i)
    da.close()
    db.close()
    return c
