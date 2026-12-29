"""Text and signatures added on top of a page, and form field values.

New text follows the same font rules as a replacement: the fonts come from a
"style run" already on the page (by default the nearest one), per character
the way Word chose them, from the embedded subset or the same-named local font.
Nothing is ever set in a font the document does not already use.

Form fields are the exception the rules cannot avoid: a field's appearance is
drawn in the font the form names (usually Helvetica, which has no Chinese).
MuPDF draws Chinese in such a field with its built-in CJK font, so a field
value with Chinese in a base-14 field font is reported as "approximate".
"""
from __future__ import annotations

import copy
import dataclasses
import io
from dataclasses import dataclass, field

import pymupdf as fitz

from . import engine
from .engine import FontCache, Glyph, PageFontInfo, Piece, Run, Span

ROW_SLACK = 2.0          # pt: a click this close above/below a run is on its row
MAX_CELL_PAD = 20.0      # pt: larger "padding" means the text is not aligned to the rule
END_SNAP = 1.5           # em: a click this close after a line's end continues that line
SIG_MAX_PX = 1200        # longest side of a stored signature image


# ------------------------------------------------------------ add text ----

@dataclass
class Placement:
    """Where new text goes and what it copies its look from."""
    x: float
    y: float                 # baseline
    size: float
    style: Run               # snapshot of the run whose fonts / colour are reused
    snapped: str             # "row+cell" | "row" | "free": how x / y were chosen


def nearest_run(runs: list[Run], x: float, y: float) -> Run | None:
    """Same row first (nearest horizontally), else the nearest run on the page.
    Only horizontal runs: new text is always written horizontally."""
    flat = [r for r in runs if r.angle == 0]
    row = [r for r in flat if r.bbox[1] - ROW_SLACK <= y <= r.bbox[3] + ROW_SLACK]
    pool = row or flat

    def dist(r):
        x0, y0, x1, y1 = r.bbox
        dx = max(x0 - x, 0, x - x1)
        dy = max(y0 - y, 0, y - y1)
        return (dx * dx + dy * dy, x0)
    return min(pool, key=dist, default=None)


def _vertical_rules(rules, y):
    return sorted(r[0] for r in rules if r[2] - r[0] < 1 and r[1] <= y + 1 and r[3] >= y - 1)


def place(doc: fitz.Document, page_no: int, x: float, y: float, runs: list[Run] | None = None,
          style_bbox=None, size: float | None = None) -> Placement | None:
    """Turn a click into a baseline position.

    On a row that already has text, the baseline is that text's. In an empty
    table cell, x goes to the cell's left rule plus the padding the row's text
    uses in its own cell, so a filled-in cell lines up with its neighbours.
    Anywhere else the click is the left end of the text's middle.
    """
    runs = engine.list_runs(doc, page_no) if runs is None else runs
    style = None
    if style_bbox is not None:
        style = next((r for r in runs if engine._same_box(r.bbox, tuple(style_bbox)) or
                      all(abs(a - b) <= 0.5 for a, b in zip(r.bbox, style_bbox))), None)
    style = style or nearest_run(runs, x, y)
    if style is None:
        return None
    req_size, size = size, size or style.size
    on_row = style.bbox[1] - ROW_SLACK <= y <= style.bbox[3] + ROW_SLACK
    if not on_row:
        return Placement(x, y + 0.35 * size, size, copy.deepcopy(style), "free")
    baseline = style.spans[0].origin[1]
    rules = engine.page_rules(doc[page_no])
    vr = _vertical_rules(rules, baseline - size * 0.3)
    end = _row_end(runs, vr, x, baseline, size)
    if end is not None:                              # just after a line's text: continue it
        return Placement(end.bbox[2], end.spans[0].origin[1], req_size or end.size,
                         copy.deepcopy(end if style_bbox is None else style), "row+end")
    left = max((v for v in vr if v <= x), default=None)
    right = min((v for v in vr if v > x), default=None)
    snapped = "row"
    if left is not None and right is not None:
        in_cell = [r for r in runs if r.angle == 0 and left <= r.bbox[0] < right and
                   r.bbox[1] - ROW_SLACK <= baseline <= r.bbox[3] + ROW_SLACK]
        if not in_cell:                              # an empty cell: align like the row's text
            own_left = max((v for v in vr if v <= style.bbox[0] + 0.5), default=None)
            pad = style.bbox[0] - own_left if own_left is not None else engine.CELL_PADDING + 1
            if not 0 <= pad <= MAX_CELL_PAD:
                pad = engine.CELL_PADDING + 1
            x = left + pad
            snapped = "row+cell"
    return Placement(x, baseline, size, copy.deepcopy(style), snapped)


def _row_end(runs: list[Run], vr: list[float], x: float, baseline: float, size: float) -> Run | None:
    """The run a click a little right of its end continues: on the same row,
    within END_SNAP em of its end, with no rule or other text in between."""
    row = [r for r in runs if r.angle == 0 and r.bbox[1] - ROW_SLACK <= baseline <= r.bbox[3] + ROW_SLACK]
    left = [r for r in row if r.bbox[2] <= x]
    if not left:
        return None
    r = max(left, key=lambda r: r.bbox[2])
    if x - r.bbox[2] > END_SNAP * size:
        return None
    if any(r.bbox[2] < v <= x for v in vr) or any(o is not r and r.bbox[2] <= o.bbox[0] <= x for o in row):
        return None
    return r


@dataclass
class AddDecision:
    pieces: list[Piece]
    glyphs: list[Glyph]
    width: float
    available: float
    fits: bool
    bbox: tuple[float, float, float, float]

    @property
    def ok(self) -> bool:
        return bool(self.pieces) and all(p.source != "none" for p in self.pieces)

    @property
    def errors(self) -> list[str]:
        return list(dict.fromkeys(p.error for p in self.pieces if p.error))


def with_cjk(style: Run, runs: list[Run], x: float, y: float) -> Run:
    """The style run, plus the CJK spans of the nearest run that has any when the
    style itself has none (a Latin-only cell): Chinese must come from a Chinese
    font the page already uses, not from the Latin one."""
    if any(engine.is_cjk(c) for s in style.spans for c in s.text):
        return style
    cjk = [r for r in runs if r.angle == 0 and any(engine.is_cjk(c) for c in r.text)]
    near = nearest_run(cjk, x, y)
    if near is None:
        return style
    base_y = style.spans[0].origin[1]      # borrowed from another line: no baseline offset
    extra = [dataclasses.replace(s, origin=(s.origin[0], base_y))
             for s in near.spans if any(engine.is_cjk(c) for c in s.text)]
    return Run(style.page, style.index, list(style.spans) + extra, style.direction)


def _check_local(p: Piece, cache: FontCache) -> None:
    engine.check_local(p, cache)


def _probe(page_no: int, pl: Placement) -> Run:
    """A zero-width run at the placement, for engine.available_width."""
    s = pl.size
    bbox = (pl.x, pl.y - 0.9 * s, pl.x + 0.01, pl.y + 0.2 * s)
    return Run(page_no, -1, [Span("", pl.style.spans[0].font, s, 0, bbox, (pl.x, pl.y))], (1.0, 0.0))


def decide_add(doc: fitz.Document, page_no: int, pl: Placement, text: str, info: PageFontInfo,
               cache: FontCache, runs: list[Run] | None = None) -> AddDecision:
    """Fonts per character from the style run (using the same font rules as replacement), laid
    out left to right from the placement; measure against the room to the right."""
    runs = engine.list_runs(doc, page_no) if runs is None else runs
    style = with_cjk(pl.style, runs, pl.x, pl.y) if any(engine.is_cjk(c) for c in text) else pl.style
    pieces = [q for p in (engine.assign_fonts(style, text, info, cache) if text else [])
              for q in cache.split(p)]
    color = pl.style.spans[0].color
    glyphs: list[Glyph] = []
    x = pl.x
    fonts: dict[int, fitz.Font] = {}
    top, bottom = pl.y - 0.9 * pl.size, pl.y + 0.2 * pl.size
    for p in pieces:
        cache.resolve(p)
        _check_local(p, cache)
        y = pl.y + p.baseline_dy
        for ch in p.text:
            glyphs.append(Glyph(ch, p, x, y, pl.size, color))
            if p.font_bytes:
                if id(p.font_bytes) not in fonts:
                    fonts[id(p.font_bytes)] = fitz.Font(fontbuffer=p.font_bytes)
                x += engine.advance(fonts[id(p.font_bytes)], ch, pl.size)
        top, bottom = min(top, y - 0.9 * pl.size), max(bottom, y + 0.2 * pl.size)
    room = engine.available_width(doc, _probe(page_no, pl), runs)
    width = x - pl.x
    return AddDecision(pieces, glyphs, width, room, width <= room + 0.5, (pl.x, top, x, bottom))


def add_text(doc: fitz.Document, page_no: int, d: AddDecision) -> None:
    engine.write_glyphs(doc, page_no, d.glyphs)


# ----------------------------------------------------------- signature ----

def clean_signature(data: bytes, remove_white: bool = True) -> tuple[bytes, int, int]:
    """PNG with a transparent background, cropped to the ink. Returns (png, w, h)."""
    from PIL import Image, ImageChops, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGBA")
    im.thumbnail((SIG_MAX_PX, SIG_MAX_PX))            # phone photos: 4000 px is far more than print needs
    if remove_white:
        # Paper (light) goes transparent; the anti-aliased edge fades instead of a hard cut.
        ink = im.convert("L").point(lambda v: 0 if v > 225 else 255 if v <= 160 else (225 - v) * 255 // 65)
        im.putalpha(ImageChops.multiply(im.getchannel("A"), ink))
    box = im.getchannel("A").getbbox()
    if box is None:
        raise ValueError("签名图片是空白的")
    im = im.crop(box)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue(), im.width, im.height


def add_signature(doc: fitz.Document, page_no: int, rect, png: bytes) -> None:
    doc[page_no].insert_image(fitz.Rect(rect), stream=png, keep_proportion=True, overlay=True)


def has_image_at(doc: fitz.Document, page_no: int, rect, tol: float = 1.0) -> bool:
    r = fitz.Rect(rect)
    for info in doc[page_no].get_image_info():
        b = fitz.Rect(info["bbox"])
        if b.intersects(r) and b.width <= r.width + tol and b.height <= r.height + tol:
            return True
    return False


def fit_rect(x: float, y: float, width: float, img_w: int, img_h: int) -> tuple[float, float, float, float]:
    """Rect of the given width at (x, y) top-left, keeping the image's aspect ratio."""
    h = width * img_h / max(img_w, 1)
    return (x, y, x + width, y + h)


# --------------------------------------------------------------- forms ----

BASE14 = {"helv", "tiro", "cour", "zadb", "symb", "helvetica", "times-roman", "courier"}
FIELD_TYPES = {fitz.PDF_WIDGET_TYPE_TEXT: "text", fitz.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
               fitz.PDF_WIDGET_TYPE_RADIOBUTTON: "radio", fitz.PDF_WIDGET_TYPE_COMBOBOX: "combo",
               fitz.PDF_WIDGET_TYPE_LISTBOX: "list"}


@dataclass
class FieldInfo:
    name: str
    kind: str                       # text | checkbox | radio | combo | list
    value: str | bool
    rect: tuple[float, float, float, float]
    options: list[str] = field(default_factory=list)
    on_state: str | None = None     # checkbox / radio: the value that means "checked"
    font: str = ""
    readonly: bool = False


def count_fields(doc: fitz.Document) -> int:
    return sum(1 for page in doc for w in page.widgets() if w.field_type in FIELD_TYPES)


def list_fields(doc: fitz.Document, page_no: int) -> list[FieldInfo]:
    out = []
    for w in doc[page_no].widgets():
        kind = FIELD_TYPES.get(w.field_type)
        if not kind:
            continue                  # buttons, signatures: nothing to fill
        on = w.on_state() if kind in ("checkbox", "radio") else None
        val = w.field_value
        if kind in ("checkbox", "radio"):
            val = bool(val) and val not in ("Off", False) and (on is None or val == on or val is True)
        opts = [o if isinstance(o, str) else o[-1] for o in (w.choice_values or [])]
        out.append(FieldInfo(w.field_name, kind, val if val is not None else "", tuple(w.rect),
                             opts, on if isinstance(on, str) else None, w.text_font or "",
                             bool(w.field_flags & 1)))
    return out


def _widget(doc: fitz.Document, page_no: int, name: str, rect=None):
    """(page, widget): the caller must hold the page, or the widget comes unbound."""
    page = doc[page_no]
    ws = [w for w in page.widgets() if w.field_name == name]
    if rect is not None:            # radio groups share a name: the rect picks the button
        ws = [w for w in ws if all(abs(a - b) <= 0.5 for a, b in zip(w.rect, rect))] or ws
    if not ws:
        raise KeyError(f"no field {name!r} on page {page_no}")
    return page, ws[0]


def approximate(doc: fitz.Document, page_no: int, name: str, value) -> bool:
    """Chinese (anything past Latin-1) typed into a field whose font is base-14."""
    if not isinstance(value, str) or all(ord(c) < 256 for c in value):
        return False
    _, w = _widget(doc, page_no, name)
    return (w.text_font or "helv").lower() in BASE14


def fill_field(doc: fitz.Document, page_no: int, name: str, value, rect=None) -> None:
    page, w = _widget(doc, page_no, name, rect)
    kind = FIELD_TYPES.get(w.field_type)
    if kind in ("checkbox", "radio"):
        w.field_value = w.on_state() if value else "Off"
    else:
        w.field_value = str(value)
    w.update()


def field_value(doc: fitz.Document, page_no: int, name: str, rect=None):
    for f in list_fields(doc, page_no):
        if f.name == name and (rect is None or all(abs(a - b) <= 0.5 for a, b in zip(f.rect, rect))):
            return f.value
    return None
