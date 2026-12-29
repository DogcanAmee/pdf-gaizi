"""Page management: delete, insert, reorder, rotate, merge, split.

Page operations never touch content. Every text edit, added text, signature and
form value stays keyed by the page number in the original file, and is applied
to the original's pages as before. The page operations only build a *layout*:
the list of pages the saved file will have, in order, each one a page of the
original, a page of another PDF (merge / insert), or a blank page, with an
extra rotation. `assemble` turns an edited copy of the original into that
layout right before saving.

So deleting a page whose cells were edited keeps those edits in the history:
undoing the delete brings the page back with them. Pages from other PDFs are
inserted as they are; to edit one, save and open the result.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

import pymupdf as fitz

from .engine import OutputExists, check_name, exists, write_file

ORIG, BLANK = "", "blank"          # Slot.src: the open file, a blank page; else a source id


@dataclass(frozen=True)
class Slot:
    src: str
    page: int                      # page number in its source (0 for blank)
    rotate: int = 0                # extra clockwise rotation, multiple of 90
    size: tuple[float, float] | None = None    # blank pages only


@dataclass
class Source:
    """Another PDF whose pages were inserted. Kept open for rendering and saving."""
    path: Path
    doc: fitz.Document

    @property
    def pages(self) -> int:
        return self.doc.page_count


@dataclass
class PageOp:
    """One page operation in the session history (undo pops it like any edit)."""
    kind: str                      # delete | rotate | move | insert
    positions: tuple[int, ...] = ()        # delete / rotate: layout positions
    degrees: int = 0                       # rotate
    order: tuple[int, ...] = ()            # move: old positions in their new order
    at: int = 0                            # insert: position of the first new page
    slots: tuple[Slot, ...] = ()           # insert
    label: str = ""

    @property
    def page(self) -> int:         # for the log and /undo's answer: the first layout position touched
        if self.kind == "insert":
            return self.at
        if self.kind == "move":
            return next((i for i, p in enumerate(self.order) if i != p), 0)
        return min(self.positions, default=0)


class PageError(ValueError):
    pass


class PartError(Exception):
    """A split part came out with the wrong page count; no part was written."""

    def __init__(self, problems: list[str]):
        super().__init__("；".join(problems))
        self.problems = problems


def identity(n: int) -> list[Slot]:
    return [Slot(ORIG, i) for i in range(n)]


def is_identity(layout: list[Slot], n: int) -> bool:
    return layout == identity(n)


def apply(layout: list[Slot], op: PageOp) -> list[Slot]:
    """The layout after op. Raises PageError when op does not fit this layout."""
    n = len(layout)

    def check(ps):
        if not ps:
            raise PageError("没有选中页面")
        bad = [p for p in ps if not 0 <= p < n]
        if bad:
            raise PageError(f"页码超出范围：{[p + 1 for p in bad]}（共 {n} 页）")

    if op.kind == "delete":
        check(op.positions)
        gone = set(op.positions)
        if len(gone) >= n:
            raise PageError("不能删掉全部页面，至少留一页")
        return [s for i, s in enumerate(layout) if i not in gone]
    if op.kind == "rotate":
        check(op.positions)
        if op.degrees % 90:
            raise PageError("只能按 90° 旋转")
        ps = set(op.positions)
        return [replace(s, rotate=(s.rotate + op.degrees) % 360) if i in ps else s
                for i, s in enumerate(layout)]
    if op.kind == "move":
        if sorted(op.order) != list(range(n)):
            raise PageError("新页序必须正好包含每一页一次")
        return [layout[i] for i in op.order]
    if op.kind == "insert":
        if not 0 <= op.at <= n:
            raise PageError(f"插入位置超出范围：{op.at + 1}")
        if not op.slots:
            raise PageError("没有要插入的页")
        return layout[:op.at] + list(op.slots) + layout[op.at:]
    raise PageError(f"unknown page operation {op.kind!r}")


def replay(n: int, ops) -> list[Slot]:
    layout = identity(n)
    for op in ops:
        layout = apply(layout, op)
    return layout


def positions_of(layout: list[Slot]) -> dict[int, int]:
    """Original page number -> its position in the layout (deleted pages are absent)."""
    return {s.page: i for i, s in enumerate(layout) if s.src == ORIG}


def assemble(doc: fitz.Document, layout: list[Slot], sources: dict[str, Source]) -> fitz.Document:
    """Rearrange doc (an edited copy of the original) in place into layout.

    The original's pages are selected in their new order first (select keeps
    their fonts, form fields and links); the other pages are then inserted at
    their final positions, in ascending order, so every insert lands where the
    layout says. Runs of consecutive pages from one source go in one insert_pdf,
    which also shares their fonts.
    """
    if is_identity(layout, doc.page_count):
        return doc
    keep = [s.page for s in layout if s.src == ORIG]
    if keep != list(range(doc.page_count)):
        doc.select(keep)
    pos = 0
    while pos < len(layout):
        s = layout[pos]
        if s.src == ORIG:
            pos += 1
            continue
        if s.src == BLANK:
            w, h = s.size or (595.0, 842.0)
            doc.new_page(pno=pos if pos < doc.page_count else -1, width=w, height=h)
            pos += 1
            continue
        end = pos
        while (end + 1 < len(layout) and layout[end + 1].src == s.src
               and layout[end + 1].page == layout[end].page + 1):
            end += 1
        doc.insert_pdf(sources[s.src].doc, from_page=s.page, to_page=layout[end].page,
                       start_at=pos if pos < doc.page_count else -1)
        pos = end + 1
    for i, s in enumerate(layout):
        if s.rotate:
            doc[i].set_rotation((doc[i].rotation + s.rotate) % 360)
    return doc


def render(slot: Slot, doc: fitz.Document, sources: dict[str, Source], dpi: int) -> bytes:
    """PNG of one layout slot as it will look in the saved file (rotation included).
    doc is the live copy of the original (with edits)."""
    if slot.src == BLANK:
        w, h = slot.size or (595.0, 842.0)
        if slot.rotate % 180:
            w, h = h, w
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, round(w * dpi / 72), round(h * dpi / 72)), False)
        pix.clear_with(255)
        return pix.tobytes("png")
    page = doc[slot.page] if slot.src == ORIG else sources[slot.src].doc[slot.page]
    m = fitz.Matrix(dpi / 72, dpi / 72).prerotate(slot.rotate)
    return page.get_pixmap(matrix=m).tobytes("png")


def parse_ranges(text: str, n: int) -> list[tuple[int, int]]:
    """'1-3, 5, 8-' -> [(0, 2), (4, 4), (7, n-1)]: 1-based and inclusive in, 0-based out."""
    out = []
    for part in re.split(r"[,，;；\s]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)?\s*[-–~～]\s*(\d+)?|(\d+)", part)
        if not m:
            raise PageError(f"看不懂的页码范围：{part!r}（写成 1-3, 5, 8- 这样）")
        if m.group(3):
            a = b = int(m.group(3))
        else:
            a = int(m.group(1) or 1)
            b = int(m.group(2) or n)
        if not 1 <= a <= b <= n:
            raise PageError(f"页码范围 {part} 超出 1–{n}")
        out.append((a - 1, b - 1))
    if not out:
        raise PageError("没有给页码范围")
    return out


def part_paths(path: str, ranges: list[tuple[int, int]], stem: str | None = None) -> list[Path]:
    """Where split writes each range: <stem>_p<a>-<b>.pdf next to path (1-based)."""
    p = Path(path)
    stem = stem or p.stem
    return [p.with_name(f"{stem}_p{a + 1}.pdf" if a == b else f"{stem}_p{a + 1}-{b + 1}.pdf")
            for a, b in ranges]


def split(path: str, ranges: list[tuple[int, int]], stem: str | None = None, *,
          overwrite: bool | Callable[[Path], bool | tuple[int, int]] = False) -> list[str]:
    """Write each range of path's pages as its own file next to it (part_paths).
    overwrite says which existing parts may be replaced: a bool for all, or a
    function of the part path giving True, False or a file_stamp (replace only
    if unchanged, see engine.write_file). A part name too long for the file
    system raises NameTooLong before any part is written. Any other part is
    created only if absent: if one
    is already on disk nothing is written, and one that appears while writing
    stops the split there (raises OutputExists, with .written = the parts
    already written). Every part is built and its page count checked before
    any is written: a wrong count raises PartError and nothing lands.
    Returns the paths written."""
    outs = part_paths(path, ranges, stem)
    for o in outs:
        check_name(o)
    may_replace = overwrite if callable(overwrite) else (lambda _p, v=bool(overwrite): v)
    replace_ok = [may_replace(o) for o in outs]
    existing = [str(o) for o, ok in zip(outs, replace_ok) if ok is False and exists(o)]
    if existing:
        raise OutputExists(existing, "")
    src = fitz.open(path)
    built, written = [], []
    try:
        for a, b in ranges:
            part = fitz.open()
            built.append(part)
            part.insert_pdf(src, from_page=a, to_page=b)
        bad = [f"{o.name} 有 {p.page_count} 页，应为 {b - a + 1} 页"
               for (a, b), o, p in zip(ranges, outs, built) if p.page_count != b - a + 1]
        if bad:
            raise PartError(bad)
        for part, out, ok in zip(built, outs, replace_ok):
            try:
                write_file(out, lambda tmp: part.save(tmp, garbage=3, deflate=True, use_objstms=1), ok)
            except OutputExists as ex:
                ex.written = written           # the parts before this one are on disk
                raise
            written.append(str(out))
    finally:
        for part in built:
            part.close()
        src.close()
    return [str(o) for o in outs]


def existing_parts(path: str) -> list[str]:
    """Split parts of path already on disk (<stem>_p<a>.pdf, <stem>_p<a>-<b>.pdf), any ranges."""
    p = Path(path)
    pat = re.compile(re.escape(p.stem) + r"_p\d+(-\d+)?\.pdf")
    return sorted(str(f) for f in p.parent.iterdir() if pat.fullmatch(f.name) and f.is_file())
