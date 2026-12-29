"""PDF engine: list text runs, decide a font per character, replace in place.

Needs PyMuPDF. Decision chain per the architecture page:
  Check subset coverage, look for a matching local font, then measure width before replacing.

Why "runs" and "per character": Word falls back font by font *per character*.
In a Word-exported PDF the cell "素食鸡" is two spans: "素食" in MS Mincho and
"鸡" in Microsoft YaHei (Mincho is a Japanese font and lacks 鸡). To keep the
result identical we reproduce that choice for every character we write.
"""
from __future__ import annotations

import difflib
import io
import logging
import math
import os
import re
import shutil
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path

import pymupdf as fitz
from fontTools.ttLib import TTCollection, TTFont

from .embedded import Subset, with_pdf_widths, without_width, writable_subset
from .fonts import LocalFont, LocalFontIndex, real_chars, strip_subset_prefix

log = logging.getLogger("pdf_rewrite.engine")


# --------------------------------------------------------------- model ----

@dataclass
class Span:
    text: str
    font: str                  # prefix-stripped basefont
    size: float
    color: int
    bbox: tuple[float, float, float, float]
    origin: tuple[float, float]
    chars: list[tuple[str, tuple[float, float], tuple]] = field(default_factory=list)  # (c, origin, bbox)
    strokes: list[float] = field(default_factory=list)   # per char: outline width (fake bold), 0 = none
    hscale: float = 1.0        # horizontal scaling (PDF Tz): glyphs are hscale x wider than size


@dataclass
class Run:
    """Adjacent spans on one line: in a table, one cell's text."""
    page: int
    index: int
    spans: list[Span]
    direction: tuple[float, float]

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.spans)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (min(s.bbox[0] for s in self.spans), min(s.bbox[1] for s in self.spans),
                max(s.bbox[2] for s in self.spans), max(s.bbox[3] for s in self.spans))

    @property
    def width(self) -> float:
        """Extent along the writing direction (rot=90 text runs down the y axis)."""
        x0, y0, x1, y1 = self.bbox
        dx, dy = self.direction
        return abs(dx) * (x1 - x0) + abs(dy) * (y1 - y0)

    @property
    def size(self) -> float:
        return self.spans[0].size

    @property
    def angle(self) -> int:
        dx, dy = self.direction
        return int(round(math.degrees(math.atan2(-dy, dx)))) % 360

    @property
    def fonts(self) -> list[str]:
        return list(dict.fromkeys(s.font for s in self.spans))


@dataclass
class Piece:
    """A stretch of new text that goes out in one font."""
    text: str
    font: str
    source: str = "none"              # subset | local | none
    font_bytes: bytes | None = None
    missing: list[str] = field(default_factory=list)
    width: float = 0.0
    baseline_dy: float = 0.0          # vertical offset vs the run's main baseline
    error: str = ""                   # why it was refused, beyond missing characters


@dataclass
class Glyph:
    """One character as it will be written: where, in what, how big."""
    ch: str
    piece: Piece                      # its font (resolved: font_bytes, source)
    x: float
    y: float
    size: float
    color: int
    stroke: float = 0.0               # > 0: also outlined at this width (render mode 2)
    hscale: float = 1.0


@dataclass
class Decision:
    pieces: list[Piece]               # fonts for the changed characters
    new_width: float
    fits: bool
    box_width: float                  # the width compared against (and --shrink scales to)
    glyphs: list[Glyph] = field(default_factory=list)
    kept: int = 0                     # characters left exactly where they were
    delta: float = 0.0                # width change along the writing direction
    kept_pieces: list[Piece] = field(default_factory=list)   # fonts of the kept characters
    size_used: float = 0.0            # < run.size when --shrink re-set the whole run
    ends: list[float] = field(default_factory=list)   # per glyph: where it ends along the writing direction
    align: str = "left"               # what stayed put when the width changed: left end, right end, middle
    room: Room | None = None          # the available space returned by cell_room

    @property
    def ok(self) -> bool:
        return all(p.source != "none" for p in self.pieces + self.kept_pieces)

    @property
    def errors(self) -> list[str]:
        return list(dict.fromkeys(p.error for p in self.pieces + self.kept_pieces if p.error))


def is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (0x2E80 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF
            or 0xFF00 <= o <= 0xFFEF or 0x3000 <= o <= 0x303F)


# ------------------------------------------------------------- reading ----

def open_pdf(path: str) -> fitz.Document:
    return fitz.open(path)


def _trace(page: fitz.Page) -> tuple[dict[tuple, float], dict[tuple, float]]:
    """What rawdict cannot see, by (char, origin):
    - outline width of characters also stroked: macOS and others fake a bold
      weight with text render mode 2 (fill + stroke);
    - the horizontal font size. rawdict's size is sqrt(h * v), which is only
      the font size when the text is not stretched (PDF Tz; Keynote uses it)."""
    strokes: dict[tuple, float] = {}
    widths: dict[tuple, float] = {}
    try:
        trace = page.get_texttrace()
    except Exception:
        return strokes, widths
    for s in trace:
        for c in s["chars"]:
            if c[0] <= 0:
                continue
            k = (chr(c[0]), round(c[2][0], 1), round(c[2][1], 1))
            if s.get("type") == 1 and s.get("linewidth"):
                strokes[k] = s["linewidth"]
            elif s.get("type") == 0:
                widths[k] = s["size"]
    return strokes, widths


# In the text it extracts, MuPDF keeps only the first 31 bytes of a font's
# /BaseFont (latin-1, subset tag included), then drops the tag:
# "AAAAAE+SourceHanSerifSC-SemiBold" comes back as "SourceHanSerifSC-SemiBo",
# an untagged name over 31 bytes loses its end.
MUPDF_NAME_BYTES = 31
SUBSET_TAG = len("ABCDEF+")


def mupdf_name(basefont: str) -> str:
    """The font name MuPDF reports in extracted text for this /BaseFont."""
    raw = basefont.lstrip("/").encode("latin-1", "replace")
    return strip_subset_prefix(raw[:MUPDF_NAME_BYTES].decode("latin-1"))


def doc_font_names(doc: fitz.Document) -> set[str]:
    """Every /BaseFont in the document as written (subset tag kept)."""
    return {f[3] for page in doc for f in page.get_fonts(full=True)}


def cut_names(basefonts) -> dict[str, list[str]]:
    """MuPDF's name -> the full names (tag stripped: FontCache's keys) it stands
    for. Two or more full names under one key are a collision."""
    out: dict[str, set[str]] = defaultdict(set)
    for bf in basefonts:
        out[mupdf_name(bf)].add(strip_subset_prefix(bf))
    return {k: sorted(v) for k, v in out.items()}


def ambiguous_name(short: str, full: list[str]) -> str:
    return (f"这里的字体认不准，不能改：这份 PDF 里有 {len(full)} 个字体名字太长，"
            f"开头都是 {short}，软件不猜是哪一个（{'、'.join(full)}）")


def list_runs(doc: fitz.Document, page_no: int) -> list[Run]:
    page = doc[page_no]
    strokes, hsizes = _trace(page)
    runs: list[Run] = []
    cut = None                  # MuPDF's name -> full names, read only when a name may be cut

    def full_name(name: str) -> str:
        # A cut name goes back to the full one only when it stands for exactly
        # one font of the document; else it stays cut and FontCache refuses it.
        nonlocal cut
        if len(name.encode("latin-1", "replace")) not in (MUPDF_NAME_BYTES, MUPDF_NAME_BYTES - SUBSET_TAG):
            return name                                   # not cut, and no cut name looks like it
        if cut is None:
            cut = cut_names(doc_font_names(doc))
        full = cut.get(name, [])
        return full[0] if len(full) == 1 else name

    for b in page.get_text("rawdict")["blocks"]:          # rawdict: every char's origin
        if b.get("type") != 0:
            continue
        for line in b["lines"]:
            cur: list[Span] = []
            for s in line["spans"]:
                chars = [(c["c"], tuple(c["origin"]), tuple(c["bbox"])) for c in s["chars"]]
                if not chars:
                    continue
                keys = [(c, round(o[0], 1), round(o[1], 1)) for c, o, _ in chars]
                size, hscale = s["size"], 1.0
                h = next((hsizes[k] for k in keys if k in hsizes), size)
                if h > 0 and abs(h - size) > 0.001 * size:
                    size = size * size / h           # the vertical size: rawdict gave sqrt(h * v)
                    hscale = h / size
                sp = Span("".join(c[0] for c in chars), full_name(strip_subset_prefix(s["font"])), size,
                          s["color"], tuple(s["bbox"]), tuple(s["origin"]), chars,
                          [strokes.get(k, 0.0) for k in keys], hscale)
                if cur and _gap(cur[-1], sp, line["dir"]) > cur[-1].size * 0.6:
                    _flush(runs, page_no, cur, line["dir"])      # new cell
                    cur = []
                cur.append(sp)
            _flush(runs, page_no, cur, line["dir"])
    return runs


def _gap(a: Span, b: Span, d) -> float:
    """Distance along the writing direction from the end of a to the start of b."""
    if abs(d[0]) >= abs(d[1]):
        return (b.bbox[0] - a.bbox[2]) if d[0] > 0 else (a.bbox[0] - b.bbox[2])
    return (b.bbox[1] - a.bbox[3]) if d[1] > 0 else (a.bbox[1] - b.bbox[3])


def _flush(runs, page_no, spans, d):
    if spans and "".join(s.text for s in spans).strip():
        runs.append(Run(page_no, len(runs), list(spans), tuple(d)))


class PageFontInfo:
    """What this page tells us about Word's font choices."""

    def __init__(self, runs: list[Run]):
        self.fallback: dict[str, Counter] = defaultdict(Counter)   # cjk -> other cjk
        self.dy: dict[tuple[str, str], list[float]] = defaultdict(list)
        self.latin: Counter = Counter()
        for r in runs:
            cjk = [s for s in r.spans if any(is_cjk(c) for c in s.text)]
            lat = [s for s in r.spans if s.text.strip() and not any(is_cjk(c) for c in s.text)]
            for s in lat:
                self.latin[s.font] += 1
            if len({s.font for s in cjk}) >= 2:
                primary = cjk[0].font
                for s in cjk[1:]:
                    if s.font != primary:
                        self.fallback[primary][s.font] += 1
                        self.dy[(primary, s.font)].append(s.origin[1] - cjk[0].origin[1])

    def fallback_for(self, primary: str) -> str | None:
        c = self.fallback.get(primary)
        return c.most_common(1)[0][0] if c else None

    def baseline_dy(self, primary: str, other: str) -> float:
        v = self.dy.get((primary, other))
        return sum(v) / len(v) if v else 0.0

    def latin_font(self) -> str | None:
        return self.latin.most_common(1)[0][0] if self.latin else None


# ------------------------------------------------------------ deciding ----

class FontCache:
    """Embedded subsets + local full fonts, loaded once per document.

    One font name can come with several subsets (macOS and Adobe apps embed a
    fresh subset per text box: seven MinionPro-Bold in one flyer). Each is kept
    as a variant; a character is written with the variant that has it.
    """

    def __init__(self, doc: fitz.Document, index: LocalFontIndex | None = None):
        self.index = index or LocalFontIndex()
        self.subset: dict[str, bytes | None] = {}
        self.subset_chars: dict[str, set[str]] = {}          # union over the variants
        self.variants: dict[str, list[Subset]] = {}
        self.local: dict[str, LocalFont | None] = {}
        self.local_bytes: dict[str, bytes] = {}
        self.local_chars: dict[str, set[str]] = {}
        seen = set()
        basefonts = set()
        for page in doc:
            for xref, ext, ftype, basefont, *_ in page.get_fonts(full=True):
                if xref in seen:
                    continue
                seen.add(xref)
                key = strip_subset_prefix(basefont)
                basefonts.add(basefont)
                buf = doc.extract_font(xref)[3] if xref > 0 else None
                self.subset.setdefault(key, buf or None)
                self.subset_chars.setdefault(key, set())
                self.variants.setdefault(key, [])
                try:
                    chars = real_chars(buf) if buf else set()
                except Exception:
                    chars = set()
                if chars:                       # Word: a TrueType subset with a Unicode cmap
                    try:
                        buf = with_pdf_widths(doc, xref, buf)
                        chars = real_chars(buf)
                        chars -= without_width(buf, chars)      # not to be had from the PDF: the coverage check refuses the replacement
                        self.variants[key].append(Subset(buf, chars))
                    except Exception:
                        pass
                else:                           # everyone else: rebuild it from the PDF
                    # Unique internal name per variant: write_glyphs tells the
                    # embedded fonts apart by it (their ToUnicode differ).
                    n = len(self.variants[key])
                    w = writable_subset(doc, xref, key if not n else f"{key}~{n}") if xref > 0 else None
                    if w:
                        w.chars -= without_width(w.data, w.chars)
                        self.variants[key].append(w)
                        chars = w.chars
                self.subset_chars[key] |= chars
        # Names MuPDF cuts the same for different fonts: list_runs leaves them cut,
        # resolve refuses them (one font for another would be a guess).
        self.ambiguous = {k: v for k, v in cut_names(basefonts).items() if len(v) > 1}

    def local_font(self, name: str) -> LocalFont | None:
        if name not in self.local:
            lf = self.index.find(name)
            self.local[name] = lf
            if lf:
                try:
                    b = _face_bytes(lf)
                    fitz.Font(fontbuffer=b)
                    self.local_bytes[name] = b
                    self.local_chars[name] = real_chars(b)
                except Exception:
                    self.local[name] = None
        return self.local[name]

    def has_char(self, font: str, ch: str) -> bool:
        """Does the font have this char at all (subset, else the local full copy)?"""
        if ch in self.subset_chars.get(font, ()):
            return True
        self.local_font(font)
        return ch in self.local_chars.get(font, ())

    def variant_for(self, font: str, text: str) -> bytes | None:
        """The embedded subset that can draw every character of text."""
        need = {c for c in text}
        for v in self.variants.get(font, ()):
            if need <= v.chars:
                return v.data
        return None

    def split(self, piece: Piece) -> list[Piece]:
        """Cut a piece where its characters live in different subsets of the font
        (only when there is no local full font to write it all with)."""
        if len(self.variants.get(piece.font, ())) < 2 or self.local_font(piece.font):
            return [piece]
        out: list[Piece] = []
        for ch in piece.text:
            if out and self.variant_for(piece.font, out[-1].text + ch):
                out[-1].text += ch
            else:
                out.append(Piece(ch, piece.font, baseline_dy=piece.baseline_dy))
        return out

    def resolve(self, piece: Piece) -> None:
        """Check the subset and then the local font for one piece.

        A local full font is preferred over the embedded subset even when the
        subset covers every character: the outlines are the same file, but
        Word's subsetter zeroes the advance widths (hmtx) and keeps them only
        in the PDF's /W array, so writing with the subset stacks glyphs.
        """
        if piece.font in self.ambiguous:
            piece.missing = list(dict.fromkeys(piece.text))
            piece.error = ambiguous_name(piece.font, self.ambiguous[piece.font])
            return
        have = self.subset_chars.get(piece.font, set())
        piece.missing = [c for c in dict.fromkeys(piece.text) if c not in have]
        if self.local_font(piece.font):
            # A local font that lacks a character (Office's Wingdings has only a
            # symbol cmap: the PDF's U+00D8 bullet is not in it) would come out in
            # a substitute font; the embedded subset that has it is the same font.
            lc = self.local_chars.get(piece.font, set())
            lacks = [c for c in piece.text if c not in lc and not c.isspace()]
            if not lacks or not self.variant_for(piece.font, piece.text):
                piece.source, piece.font_bytes = "local", self.local_bytes[piece.font]
                return
        if not piece.missing:
            buf = self.variant_for(piece.font, piece.text)
            if buf:
                piece.source, piece.font_bytes = "subset", buf


def check_local(p: Piece, cache: FontCache) -> None:
    """A local full font can still lack a character (a Latin font and Chinese, or
    a symbol no font here has): then nothing can draw it, so the piece is refused
    like a missing font instead of writing an empty box."""
    if p.source == "local":
        have = cache.local_chars.get(p.font, set())
        missing = [c for c in dict.fromkeys(p.text) if c not in have and not c.isspace()]
        if missing:
            p.source, p.font_bytes, p.missing = "none", None, missing


def _face_bytes(lf: LocalFont) -> bytes:
    tt = TTCollection(lf.path).fonts[lf.index] if lf.path.lower().endswith(".ttc") else TTFont(lf.path)
    # MuPDF writes /W [0 65535 <space width>] for fixed-pitch fonts, so MS Mincho's
    # full-width CJK would advance half an em. Clear the flag; metrics stay as-is.
    tt["post"].isFixedPitch = 0
    buf = io.BytesIO()
    tt.save(buf)
    return buf.getvalue()


def assign_fonts(run: Run, new_text: str, info: PageFontInfo, cache: FontCache,
                 hints: list[list[str]] | None = None,
                 kept: list[str | None] | None = None) -> list[Piece]:
    """Reproduce Word's per-character font choice for the new text.

    hints[j], when given, are the fonts of the old non-CJK characters nearest to
    where new_text[j] goes: a digit typed over "19" takes the font "19" was in.
    Outside Word a line often opens with a symbol font (a Wingdings bullet), so
    "the run's Latin font" alone is not enough: a Latin character goes to the
    first of (hints, the run's Latin fonts, the page's) that has it.

    A space takes the font of the text it stands in (_space_font). kept[j] is
    the font new_text[j] already has on the page, for characters that stay.
    """
    cjk_fonts = [s.font for s in run.spans if any(is_cjk(c) for c in s.text)]
    primary = cjk_fonts[0] if cjk_fonts else run.spans[0].font
    fallback = next((f for f in dict.fromkeys(cjk_fonts) if f != primary), None) \
        or info.fallback_for(primary)
    latins = [s.font for s in run.spans if s.text.strip() and not any(is_cjk(c) for c in s.text)]
    latin = (latins[0] if latins else None) or info.latin_font() or primary
    page_latins = [f for f, _ in info.latin.most_common()]

    def pick(ch: str, near: list[str]) -> str:
        if is_cjk(ch):
            return primary if cache.has_char(primary, ch) else (fallback or primary)
        return next((c for c in dict.fromkeys([*near, latin, *latins, *page_latins])
                     if c and cache.has_char(c, ch)), latin)

    chosen = ["" if ch.isspace() else pick(ch, hints[j] if hints else []) for j, ch in enumerate(new_text)]
    on_page = [(kept[j] if kept else None) or f for j, f in enumerate(chosen)]
    for j, ch in enumerate(new_text):
        if ch.isspace():            # a CJK neighbour: the Latin font, as Word does
                                    # (Mincho's space is half an em, Cambria's ~0.2)
            f = _space_font(new_text, on_page, j)
            chosen[j] = pick(ch, [f] if f else [latin, *(hints[j] if hints else [])])

    pieces: list[Piece] = []
    for ch, f in zip(new_text, chosen):
        if pieces and pieces[-1].font == f:
            pieces[-1].text += ch
        else:
            pieces.append(Piece(ch, f))

    base_y = run.spans[0].origin[1]
    seen_dy = {s.font: s.origin[1] - base_y for s in run.spans}
    for p in pieces:
        p.baseline_dy = seen_dy.get(p.font, info.baseline_dy(primary, p.font))
    return pieces


def _space_font(text: str, fonts: list[str], j: int) -> str | None:
    """The font for the space text[j] from the nearest non-space on each side:
    Latin on both sides in one font: that font; in two fonts: the one before the
    space (what a space typed after a word does). At the start or end of the line
    the one side there is decides. None next to CJK: the caller's Latin font."""
    before = next((i for i in range(j - 1, -1, -1) if not text[i].isspace()), None)
    after = next((i for i in range(j + 1, len(text)) if not text[i].isspace()), None)
    sides = [i for i in (before, after) if i is not None]
    if not sides or any(is_cjk(text[i]) for i in sides):
        return None
    return fonts[sides[0]]


# ---------------------------------------------------- available width ----

PAGE_MARGIN = 36        # pt: right margin assumed when no run reaches further
CELL_PADDING = 2        # pt kept clear of a table rule
SPACE_EM = 0.25         # "one space" before the next run on the line, in em
SAME_LINE = 0.5         # another run is on this line if it covers > 50% of this run's height
# Telling a cell's alignment (cell_room): text is "at" a rule when it is this close to it
EDGE_EM, EDGE_PT = 0.5, 6.0          # the larger of the two (Word's usual cell padding is 5.4pt)
RULE_MAX = 4.0          # pt: a drawn box thinner than this is a rule, wider is shading
CENTER_TOL = 1.0        # pt: the room left and right of centred text differs by less
APART_EM = 0.81         # nearer than this MuPDF reads two texts of a line as one run (measured: 0.8)
PEER_TOL = 0.5          # pt: two lines of a column share an edge (fonts differ by 0.3)
FIT_TOL = 0.5           # pt a text may be wider than its room
BLANK_EM = 2.0          # a blank over EDGE_PT + this may be used when no line tells the alignment


def page_rules(page: fitz.Page) -> list[tuple[float, float, float, float]]:
    """Lines and rectangles drawn on the page (table rules are thin 're' items)."""
    out = []
    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "l":
                out.append(tuple(fitz.Rect(it[1], it[2]).normalize()))
            elif it[0] == "re":
                out.append(tuple(it[1]))
    return out


def available_width(doc: fitz.Document, run: Run, runs: list[Run] | None = None,
                    rules: list | None = None) -> float:
    """Room from the run's start to the nearest obstacle along the writing direction:
    the next run on the same line (less a space), a rule across the line (less
    padding), or the page's text edge. Never less than the run's own width.

    Everything is projected into the run's frame: u along the writing direction,
    v across it, so rotated runs follow the same rules.
    """
    page = doc[run.page]
    runs = list_runs(doc, run.page) if runs is None else runs
    rules = page_rules(page) if rules is None else rules
    dx, dy = run.direction

    def uv(r):
        pts = [(dx * x + dy * y, -dy * x + dx * y) for x in (r[0], r[2]) for y in (r[1], r[3])]
        us, vs = [p[0] for p in pts], [p[1] for p in pts]
        return min(us), max(us), min(vs), max(vs)

    u0, u1, v0, v1 = uv(run.bbox)
    height = max(v1 - v0, 0.01)
    stops = []
    for other in runs:
        if other is run or _same_box(other.bbox, run.bbox):
            continue
        ou0, _, ov0, ov1 = uv(other.bbox)
        if ou0 >= u1 - 0.5 and min(v1, ov1) - max(v0, ov0) > SAME_LINE * height:
            stops.append(ou0 - SPACE_EM * run.size)
    for r in rules:
        ru0, ru1, rv0, rv1 = uv(r)
        if ru1 - ru0 < 1 and ru0 >= u1 and rv0 <= v0 + 1 and rv1 >= v1 - 1:
            stops.append(ru0 - CELL_PADDING)
    page_u = uv(tuple(page.rect))[1] - PAGE_MARGIN
    stops.append(max(page_u, max(uv(r.bbox)[1] for r in runs)))
    return max(min(stops) - u0, run.width)


@dataclass
class Room:
    """The available space for a run: how wide its text may get, and what stays put meanwhile
    (align: its left end, its right end or its middle).

    align "either": nothing tells left from right. Text that fits from the left end is set
    from there, only wider text keeps the right end and grows into the blank on the left.
    anchor then holds the width from the left end, and where the two ends are: a run
    edited again is set as if it were edited for the first time.
    align "start": as "left", for a run whose last spaces hang over the right rule.
    With any align but "left" the spaces at the run's ends are left out."""
    width: float
    align: str = "left"
    anchor: tuple[float, float, float] | None = None


def cell_room(doc: fitz.Document, run: Run, runs: list[Run] | None = None,
              rules: list | None = None, peers: list[Run] | None = None) -> Room:
    """The room of a run that is right-aligned or centred between two table rules: up to
    the rule, or the text in the cell, on its left (centred: the same on both sides).
    Any other run, or one whose alignment does not show, grows from its left end:
    available_width, or up to the cell's own right rule ("start") when the spaces after
    the text hang over it. Measured from the end of those, the rule would not count.

    Only lines of the column (between the same two rules) of another width can tell: they
    share the run's left end, its right end or its middle. The run is right-aligned when it
    ends at the right rule and more of them share its right end than its left; centred when
    both sides are equally far and most share its middle. With no such line nothing says
    centred, and an indented left-aligned run looks just like a right-aligned one: with a
    large blank on its left (BLANK_EM) it is "either".

    peers: the runs those lines are looked up in, by default runs. A caller with edits
    gives the original page's, so that the answer does not depend on what was edited first.
    """
    runs = list_runs(doc, run.page) if runs is None else runs
    rules = page_rules(doc[run.page]) if rules is None else rules
    to_uv, _ = _frame(run)

    def uv(r):
        pts = [to_uv(x, y) for x in (r[0], r[2]) for y in (r[1], r[3])]
        us, vs = [p[0] for p in pts], [p[1] for p in pts]
        return min(us), max(us), min(vs), max(vs)

    def ink(r: Run):
        """Its extent without the spaces at either end."""
        at = [uv(b) for sp in r.spans for c, _, b in sp.chars if not c.isspace()]
        return min(a[0] for a in at), max(a[1] for a in at), min(a[2] for a in at), max(a[3] for a in at)

    lines = [q for q in map(uv, rules) if q[1] - q[0] < RULE_MAX]

    def cell(box):
        """The rules left and right of it: (end of one, start of the other)."""
        u0, u1, v0, v1 = box
        across = [q for q in lines if q[2] <= v0 + 1 and q[3] >= v1 - 1]
        return (max((q[1] for q in across if q[1] <= u0 + 0.5), default=None),
                min((q[0] for q in across if q[0] >= u1 - 0.5), default=None))

    u0, u1, v0, v1 = box = ink(run)
    left, right = cell(box)

    def from_left():
        """The room from the left end of what shows, inside this cell's right rule."""
        shown = _visible(run)
        return max(min(available_width(doc, shown, runs, rules), right - CELL_PADDING - u0), shown.width)
    if right is not None and uv(run.bbox)[1] > right:
        today = Room(from_left(), "start")
    else:
        today = Room(available_width(doc, run, runs, rules))
    if left is None or right is None:
        return today
    others = [(r, ink(r)) for r in runs if not (r is run or _same_box(r.bbox, run.bbox))]
    line = [(r, o) for r, o in others if min(v1, o[3]) - max(v0, o[2]) > SAME_LINE * (v1 - v0)]
    beside = [o for _, o in line if o[1] > left and o[0] < right]
    if any(o[1] > u0 + 0.5 for o in beside):            # text after it, or on top of it
        return today
    if peers is not None:
        others = [(r, ink(r)) for r in peers if not _same_box(r.bbox, run.bbox)]
    column = [o for r, o in others if r.angle == run.angle and abs((o[1] - o[0]) - (u1 - u0)) > 1
              and all(a is not None and abs(a - b) <= PEER_TOL for a, b in zip(cell(o), (left, right)))]
    share = lambda f: sum(abs(f(o) - f(box)) <= PEER_TOL for o in column)
    by_left, by_right, by_middle = (share(f) for f in (
        lambda o: o[0], lambda o: o[1], lambda o: (o[0] + o[1]) / 2))
    edge = max(EDGE_EM * run.size, EDGE_PT)
    before, after = u0 - left, right - u1
    blank = u0 - max([left] + [o[1] for o in beside])

    # How far it may reach: text on the line, in its cell or the next, must stay a text of
    # its own. Once the two read as one run, editing either would move both. MuPDF counts
    # from the end of the spaces after a text, so its whole box is what matters.
    def apart(r):
        return APART_EM * max(run.size, *(sp.size for sp in r.spans)) + FIT_TOL
    low = max([left + CELL_PADDING] + [uv(r.bbox)[1] + apart(r) for r, o in line if o[1] <= u0 + 0.5])
    high = min([right - CELL_PADDING] + [uv(r.bbox)[0] - apart(r) for r, o in line if o[0] >= u1 - 0.5])
    if after <= edge < before:
        width = max(u1 - low, u1 - u0)
        if by_right > by_left:
            return Room(width, "right")
        if not by_left and not by_right and blank > EDGE_PT + BLANK_EM * run.size and width > from_left():
            old = _old_chars(_visible(run))
            return Room(width, "either", (from_left(), old[0].u, old[-1].u + old[-1].adv))
    elif min(before, after) > edge and abs(before - after) <= CENTER_TOL and not beside \
            and not run.text[0].isspace() and by_middle > max(by_left, by_right):
        middle = (u0 + u1) / 2
        return Room(max(2 * min(middle - low, high - middle), u1 - u0), "center")
    return today


def _same_box(a, b) -> bool:
    return all(abs(x - y) <= 0.01 for x, y in zip(a, b))


def decide(doc: fitz.Document, run: Run, new_text: str, info: PageFontInfo,
           cache: FontCache, room: Room | None = None, shrink: bool = False) -> Decision:
    """Lay out new_text over the run, changing only what differs.

    Characters the old and new text share (difflib) keep their exact original
    position, font, size and colour, shifted along the writing direction by the
    width change of everything before them. Only inserted / replaced characters
    are set fresh, with Word's per-character font choice. Re-typesetting the whole
    line instead drifts: Word's kerning and rounding are not ours.

    The width check compares the new width against room.width, by default the run's own
    cell_room (a caller passes the original cell's when this run is itself a
    replacement); a change that does not widen the run always passes. With shrink,
    a run that does not fit is re-set whole at the size that fits (its original
    positions cannot survive a size change).

    Right-aligned and centred text is then moved as a whole, so that its right end
    or its middle is where it was. The spaces at its ends are left out (as for every
    align but "left"): they do not show, and Word sets them off from the text by a gap
    of their own, behind which a character typed at the end would land.

    Where nothing tells the alignment (Room "either") the text goes from the left end if it
    fits there, and else keeps its right end. d.box_width is the wider of the two rooms
    whatever the text, so new_width <= box_width says whether it fits here too.
    """
    room = cell_room(doc, run) if room is None else room
    box, align, end = room.width, room.align, None
    if align != "left":
        run, new_text = _visible(run), new_text.strip() or new_text
    if align == "either":
        left_width, start, end = room.anchor
        d = _layout(run, new_text, info, cache, run.size, fresh=False)
        if d.new_width <= left_width + FIT_TOL:
            _shift(run, d, start - _old_chars(run)[0].u)
            d.box_width, d.room = box, room
            return d
        align = "right"
    elif align == "start":
        align = "left"
    d = _layout(run, new_text, info, cache, run.size, fresh=False)
    old_width = _hold(run, d, align, end)
    d.box_width, d.room = box, room
    d.fits = (d.delta if align == "left" else d.new_width - old_width) <= 0 \
        or d.new_width <= max(box, old_width) + FIT_TOL
    if shrink and not d.fits:
        whole = _layout(run, new_text, info, cache, run.size, fresh=True)
        _hold(run, whole, align, end)
        size = run.size * box / whole.new_width
        s = _layout(run, new_text, info, cache, size, fresh=True)
        _hold(run, s, align, end)
        d.glyphs, d.size_used = s.glyphs, size
    return d


def _shift(run: Run, d: Decision, move: float) -> None:
    """Move the laid-out glyphs along the writing direction. What is only the rounding of
    positions read back from the page is left alone: nothing changed, nothing moves."""
    if abs(move) > 0.01:
        dx, dy = _frame(run)[1](move, 0)
        for g in d.glyphs:
            g.x, g.y = g.x + dx, g.y + dy


def _visible(run: Run) -> Run:
    """The run without the spaces at its ends."""
    flags = [not c.isspace() for sp in run.spans for c, _, _ in sp.chars]
    a, b = flags.index(True), len(flags) - flags[::-1].index(True)
    spans, at = [], 0
    for sp in run.spans:
        lo, hi = max(a - at, 0), min(b - at, len(sp.chars))
        at += len(sp.chars)
        if lo < hi:
            cs = sp.chars[lo:hi]
            box = tuple(f(c[2][k] for c in cs) for k, f in enumerate((min, min, max, max)))
            spans.append(replace(sp, text="".join(c[0] for c in cs), bbox=box, origin=cs[0][1],
                                 chars=cs, strokes=sp.strokes[lo:hi]))
    return replace(run, spans=spans)


def _hold(run: Run, d: Decision, align: str, end: float | None = None) -> float:
    """Move the laid-out glyphs so the run's right end (or `end`, if given) or its middle
    stays where it was, and set d.new_width to match. Returns the old width it compares with."""
    d.align = align
    old = [(o.u, o.u + o.adv) for o in _old_chars(run) if not o.ch.isspace()]
    to_uv, _ = _frame(run)
    new = [(to_uv(g.x, g.y)[0], end) for g, end in zip(d.glyphs, d.ends) if not g.ch.isspace()]
    if align == "left" or not old or not new:
        return run.width
    (a, b), (x, y) = (old[0][0], old[-1][1]), (new[0][0], new[-1][1])
    _shift(run, d, (b if end is None else end) - y if align == "right" else (a + b - x - y) / 2)
    d.new_width = y - x
    return b - a


@dataclass
class _Old:
    ch: str
    u: float                 # along the writing direction
    v: float                 # across it (the baseline)
    adv: float               # to the next char's origin; the last one: its bbox
    span: Span
    stroke: float = 0.0


def _frame(run: Run):
    dx, dy = run.direction
    to_uv = lambda x, y: (dx * x + dy * y, -dy * x + dx * y)
    to_xy = lambda u, v: (dx * u - dy * v, dy * u + dx * v)
    return to_uv, to_xy


def _old_chars(run: Run) -> list[_Old]:
    to_uv, _ = _frame(run)
    flat = [(c, o, b, sp, sp.strokes[k] if k < len(sp.strokes) else 0.0)
            for sp in run.spans for k, (c, o, b) in enumerate(sp.chars)]
    out = []
    for i, (c, o, b, sp, st) in enumerate(flat):
        u, v = to_uv(*o)
        if i + 1 < len(flat):
            adv = to_uv(*flat[i + 1][1])[0] - u
        else:
            us = [to_uv(x, y)[0] for x in (b[0], b[2]) for y in (b[1], b[3])]
            adv = max(us) - min(us)
        out.append(_Old(c, u, v, adv, sp, st))
    return out


def _hints(old: list[_Old], ops, n: int) -> list[list[str]]:
    """Per new character: the fonts of the old non-CJK characters, nearest first:
    what it replaces, then outwards along the line."""
    latin = [not is_cjk(o.ch) and not o.ch.isspace() for o in old]
    hints: list[list[str]] = [[] for _ in range(n)]
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            continue
        # outside the replaced stretch, nearest first (a tie goes to the one before)
        around = sorted(list(range(i1)) + list(range(i2, len(old))),
                        key=lambda i: (i1 - 1 - i, 0) if i < i1 else (i - i2, 1))
        order = list(range(i1, i2)) + around
        for j in range(j1, j2):
            k = min(i1 + (j - j1), i2 - 1) if i2 > i1 else None
            cand = ([k] if k is not None else []) + order
            hints[j] = list(dict.fromkeys(old[i].span.font for i in cand if latin[i]))
    return hints


def _layout(run: Run, new_text: str, info: PageFontInfo, cache: FontCache,
            size: float, fresh: bool) -> Decision:
    old = _old_chars(run)
    _, to_xy = _frame(run)
    ops = ([("replace", 0, len(old), 0, len(new_text))] if fresh else
           difflib.SequenceMatcher(None, run.text, new_text, autojunk=False).get_opcodes())
    per_char: list[Piece] = []
    stays: list[str | None] = [None] * len(new_text)
    for tag, i1, i2, j1, _ in ops:
        if tag == "equal":
            stays[j1:j1 + i2 - i1] = [o.span.font for o in old[i1:i2]]
    for q in assign_fonts(run, new_text, info, cache, _hints(old, ops, len(new_text)), stays):
        for p in cache.split(q):                          # whole text: rules depend on context
            cache.resolve(p)
            check_local(p, cache)
            per_char += [p] * len(p.text)
    kept_fonts: dict[tuple, Piece] = {}
    fonts = {}

    def kept_piece(font: str, ch: str) -> Piece:
        kp = Piece(ch, font)
        cache.resolve(kp)
        check_local(kp, cache)              # no substitute font for a kept character either
        k = (font, id(kp.font_bytes))
        return kept_fonts.setdefault(k, kp)

    def font_obj(p: Piece):
        if id(p.font_bytes) not in fonts:
            fonts[id(p.font_bytes)] = fitz.Font(fontbuffer=p.font_bytes)
        return fonts[id(p.font_bytes)]

    main_v = old[0].v
    glyphs: list[Glyph] = []
    ends: list[float] = []
    changed: list[tuple[int, Piece]] = []
    delta, kept = 0.0, 0
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            for k in range(i2 - i1):
                o = old[i1 + k]
                glyphs.append(Glyph(o.ch, kept_piece(o.span.font, o.ch), *to_xy(o.u + delta, o.v),
                                    o.span.size, o.span.color, o.stroke, o.span.hscale))
                ends.append(o.u + delta + o.adv)
            kept += i2 - i1
            continue
        start = (old[i1].u if i1 < len(old) else old[-1].u + old[-1].adv) + delta
        u = start
        near = old[i1 - 1] if i1 > 0 else old[min(i2, len(old) - 1)]
        for j in range(j1, j2):
            p, ch = per_char[j], new_text[j]
            same = [o for o in reversed(old[:i1]) if o.span.font == p.font] + \
                   [o for o in old[i2:] if o.span.font == p.font]
            v = same[0].v if same else main_v + (p.baseline_dy if abs(run.direction[0]) >= abs(run.direction[1]) else 0)
            # Size, stretch, colour and faked bold follow what is typed over,
            # else the character before.
            ref = old[min(i1 + j - j1, i2 - 1)] if i2 > i1 else near
            sz = ref.span.size * size / run.size
            glyphs.append(Glyph(ch, p, *to_xy(u, v), sz, ref.span.color, ref.stroke * sz / ref.span.size,
                                ref.span.hscale))
            changed.append((j, p))
            if p.font_bytes:
                u += advance(font_obj(p), ch, sz) * ref.span.hscale
            ends.append(u)
        delta += (u - start) - sum(o.adv for o in old[i1:i2])

    pieces: list[Piece] = []              # the changed characters, grouped by font for reports
    last = -2
    for j, p in changed:
        if pieces and pieces[-1].font == p.font and last == j - 1:
            pieces[-1].text += new_text[j]
        else:
            pieces.append(Piece(new_text[j], p.font, p.source, p.font_bytes, baseline_dy=p.baseline_dy,
                                error=p.error))
        pieces[-1].missing = [c for c in dict.fromkeys(pieces[-1].text) if c in p.missing]
        last = j
    width = run.width + delta
    return Decision(pieces, width, True, run.width, glyphs, kept, delta,
                    list(kept_fonts.values()), size, ends)



def advance(font: "fitz.Font", ch: str, size: float) -> float:
    """Horizontal advance of one glyph. Falls back to 1 em (CJK) / 0.5 em when
    the font carries no width for it (Word's subsets)."""
    try:
        a = font.glyph_advance(ord(ch))
    except Exception:
        a = 0.0
    if a <= 0.01:
        a = 1.0 if is_cjk(ch) else 0.5
    return a * size


def piece_width(p: Piece, size: float) -> float:
    font = fitz.Font(fontbuffer=p.font_bytes)
    return sum(advance(font, ch, size) for ch in p.text)

# ----------------------------------------------------------- replacing ----

CHAR_TOL = 0.1          # pt: an unedited character found this close has not moved
DOUBLE_EM = 0.1         # the same character again this close (em): a doubled "bold", one with it
HIT_INSET = 0.12        # MuPDF's redaction ignores the outer 10% of a character's box

Char = tuple            # (character, origin, bbox)


class CannotErase(Exception):
    """The run cannot be removed without taking other text with it (or at all).
    The document may already be changed: the caller drops or rebuilds it."""


def page_chars(page: fitz.Page) -> list[Char]:
    return [(c["c"], tuple(c["origin"]), tuple(c["bbox"]))
            for b in page.get_text("rawdict")["blocks"] if b.get("type") == 0
            for line in b["lines"] for s in line["spans"] for c in s["chars"]]


TAKE_CELL = 1.0         # pt; _take's squares: a few characters each, much wider than CHAR_TOL


def _take(chars: list[Char], wanted: list[Char], tol: float, key=lambda c: c[0],
          fits=lambda w, c: True) -> tuple[list[Char], list[Char]]:
    """Pair every wanted character with the nearest of chars (same key, origin within
    tol, fits(wanted, char), each used once): (chars left over, wanted not found).
    Spaces are left out: MuPDF makes some up from gaps, so they come and go.

    Looked up by square of the page, not one by one: a long table has thousands of
    the same digit. Every square within reach is looked at, so a pair on either side
    of a border is found (reach is over tol: rounding must not lose one at the limit)."""
    reach = 1.5 * tol
    at: dict[tuple, list[int]] = defaultdict(list)
    for i, c in enumerate(chars):
        if not c[0].isspace():
            at[key(c), math.floor(c[1][0] / TAKE_CELL), math.floor(c[1][1] / TAKE_CELL)].append(i)
    used, missing = set(), []
    for w in wanted:
        if w[0].isspace():
            continue
        k, (x, y) = key(w), w[1]
        best = None                         # (distance, place in chars, its square)
        for i in range(math.floor((x - reach) / TAKE_CELL), math.floor((x + reach) / TAKE_CELL) + 1):
            for j in range(math.floor((y - reach) / TAKE_CELL), math.floor((y + reach) / TAKE_CELL) + 1):
                for n in at.get((k, i, j), ()):
                    a, b = chars[n][1]
                    d = max(abs(a - x), abs(b - y))
                    if d <= tol and (best is None or (d, n) < best[:2]) and fits(w, chars[n]):
                        best = (d, n, (k, i, j))
        if best is None:
            missing.append(w)
        else:
            used.add(best[1])
            at[best[2]].remove(best[1])
    return [c for i, c in enumerate(chars) if i not in used and not c[0].isspace()], missing


def _split_page(page: fitz.Page, run: Run) -> tuple[list[Char], list[Char]]:
    """The page's characters: (the run's own, everything else). A second copy of a
    run's character drawn on the same spot (imitation bold) belongs to the run."""
    own = [c for s in run.spans for c in s.chars]
    at = {(c, round(o[0], 2), round(o[1], 2)) for c, o, _ in own}
    by: dict[str, list[Char]] = defaultdict(list)
    for c in own:
        by[c[0]].append(c)
    tol = DOUBLE_EM * run.size
    mine, others = [], []
    for c in page_chars(page):
        double = not c[0].isspace() and any(
            abs(o[1][0] - c[1][0]) <= tol and abs(o[1][1] - c[1][1]) <= tol for o in by.get(c[0], ()))
        (mine if double or (c[0], round(c[1][0], 2), round(c[1][1], 2)) in at else others).append(c)
    return mine, others


def run_chars(doc: fitz.Document, run: Run) -> list[Char]:
    """What replace_run will take off the page."""
    return _split_page(doc[run.page], run)[0]


def _touch(a, b) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _erase_rect(box, near: list[Char]) -> fitz.Rect | None:
    """Where to redact to remove the character in box and nothing in near: all of
    box when nothing reaches into it, else a dot clear of the neighbours' boxes
    (lines set tighter than the font's height overlap, their glyphs do not)."""
    near = [c for c in near if _touch(c[2], box)]
    if not near:
        return fitz.Rect(box)
    x0, y0, x1, y1 = box

    def clear(x, y, chars):                 # distance to the nearest box that would be hit
        out = 1e9
        for _, _, (a, b, c, d) in chars:
            w, h = (c - a) * HIT_INSET, (d - b) * HIT_INSET
            out = min(out, max(a + w - x, x - (c - w), b + h - y, y - (d - h)))
        return out

    steps = [0.5, 0.45, 0.55, 0.4, 0.6, 0.35, 0.65, 0.3, 0.7, 0.25, 0.75, 0.2, 0.8]     # centre first
    dots = [(x0 + (x1 - x0) * i, y0 + (y1 - y0) * j) for i in steps for j in steps]
    # Other text's spaces are spared when possible, its characters always.
    for chars in (near, [c for c in near if not c[0].isspace()]):
        x, y = max(dots, key=lambda p: clear(*p, chars))
        if clear(x, y, chars) > 0.05:
            return fitz.Rect(x - 0.03, y - 0.03, x + 0.03, y + 0.03)
    return None


def _erase(page: fitz.Page, run: Run) -> None:
    """Take the run's characters off the page, and only those: checked afterwards."""
    own, others = _split_page(page, run)
    near = [c for c in others if _touch(c[2], run.bbox)]
    rects = [_erase_rect(c[2], near) for c in own] if near else [fitz.Rect(run.bbox)]
    if None in rects:
        raise CannotErase("no free spot")
    for r in rects:
        page.add_redact_annot(r, cross_out=False)
    page.apply_redactions(images=0, graphics=0)      # keep table borders
    left, lost = _take(page_chars(page), others, CHAR_TOL)
    if lost or not len(_take(left, own, CHAR_TOL)[1]) == sum(not c[0].isspace() for c in own):
        raise CannotErase(f"{len(lost)} other character(s) lost")


def replace_run(doc: fitz.Document, run: Run, d: Decision) -> float:
    """Remove the run's glyphs and write d.glyphs. Returns the font size used.
    Raises CannotErase when other text would go with them."""
    _erase(doc[run.page], run)
    write_glyphs(doc, run.page, d.glyphs, run.angle)
    return d.size_used


def write_glyphs(doc: fitz.Document, page_no: int, glyphs: list[Glyph], angle: int = 0) -> None:
    """Write glyphs one text object each, keep the PDF's font names, fix ToUnicode."""
    page = doc[page_no]
    before = {f[0] for f in page.get_fonts()}
    fonts: dict[int, fitz.Font] = {}
    wanted = {}                                # MuPDF's name for the font -> the PDF's name
    written: dict[str, dict[int, str]] = defaultdict(dict)   # MuPDF's name -> {gid: char}
    for g in glyphs:
        if not g.piece.font_bytes:
            continue
        if id(g.piece.font_bytes) not in fonts:
            fonts[id(g.piece.font_bytes)] = fitz.Font(fontbuffer=g.piece.font_bytes)
        font = fonts[id(g.piece.font_bytes)]
        wanted[font.name] = g.piece.font
        written[font.name][font.has_glyph(ord(g.ch))] = g.ch
        # One text object per character: written together, MuPDF joins them into
        # a TJ whose offsets are rounded to 1/1000 em, and kept characters drift.
        c = g.color
        tw = fitz.TextWriter(page.rect, color=((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255))
        tw.append(fitz.Point(g.x, g.y), g.ch, font=font, fontsize=g.size)
        m = fitz.Matrix(g.hscale, 1) * fitz.Matrix(angle) if angle or g.hscale != 1 else None
        tw.write_text(page, morph=(fitz.Point(g.x, g.y), m) if m else None,
                      render_mode=2 if g.stroke else 0)
        if g.stroke:                # MuPDF picks its own outline width; use the original's
            cx = page.get_contents()[-1]
            doc.update_stream(cx, re.sub(rb"\n2 Tr\n[\d.]+ w\n", f"\n2 Tr\n{g.stroke:g} w\n".encode(),
                                         doc.xref_stream(cx), count=1))
    by_pdf_name = {v: k for k, v in wanted.items()}
    ours = doc.__dict__.setdefault("_pdf_rewrite_fonts", {})      # xref -> MuPDF's name
    for xref, _, _, basefont, *_ in page.get_fonts():
        # MuPDF names the font "MS Mincho Regular"; Word called it "MS Mincho".
        if xref not in before and basefont in wanted:
            ours[xref] = basefont
            _set_font_name(doc, xref, wanted[basefont])
        # Ours, new or reused (MuPDF shares an inserted font across pages); Word's carry a subset tag.
        key = ours.get(xref) or (basefont if basefont in wanted else by_pdf_name.get(basefont))
        if key in written and basefont[6:7] != "+":
            _fix_tounicode(doc, xref, written[key])


def run_after(doc: fitz.Document, run: Run, d: Decision | None = None) -> Run | None:
    """The run that replace_run left where `run` was (list_runs renumbers the page).
    With d, the one that holds the glyphs it wrote: on tight lines a neighbour
    can cover more of the old box than a short new text does."""
    if d is not None:
        at = [(g.x, g.y) for g in d.glyphs if not g.ch.isspace()]
        def held(r):
            os = [o for s in r.spans for _, o, _ in s.chars]
            return sum(any(abs(x - a) <= 0.3 and abs(y - b) <= 0.3 for a, b in os) for x, y in at)
        best = max(((held(r), -r.index, r) for r in list_runs(doc, run.page)), default=None, key=lambda t: t[:2])
        return best[2] if best and best[0] else None

    def overlap(a, b):
        w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
        return w * h if w > 0 and h > 0 else 0.0
    best = max(list_runs(doc, run.page), key=lambda r: overlap(r.bbox, run.bbox), default=None)
    return best if best and overlap(best.bbox, run.bbox) > 0 else None


# ToUnicode: MuPDF writes it from the font's cmap, and where several code points
# share a glyph (Calibri: U+0020/U+00A0 space, U+002D/U+2010 hyphen) it keeps
# the wrong one, so the new text cannot be searched or copied. We rewrite the
# entries for the glyphs we actually wrote.

_HEX = r"<([0-9a-fA-F]*)>"


def _utf16(h: str, add: int = 0) -> str:
    # MuPDF writes code points above U+FFFF raw (<2146d>), not as surrogate pairs.
    if len(h) % 2:
        return chr(int(h, 16) + add)
    b = bytes.fromhex(h)
    if add:
        b = (int.from_bytes(b, "big") + add).to_bytes(len(b), "big")
    return b.decode("utf-16-be", "replace")


def _read_tounicode(cmap: str) -> dict[int, str]:
    m: dict[int, str] = {}
    for block in re.findall(r"beginbfrange(.*?)endbfrange", cmap, re.S):
        for lo, hi, dst in re.findall(_HEX + r"\s*" + _HEX + r"\s*(<[0-9a-fA-F]*>|\[[^\]]*\])", block):
            lo, hi = int(lo, 16), int(hi, 16)
            if dst.startswith("["):
                for i, h in enumerate(re.findall(_HEX, dst)):
                    m[lo + i] = _utf16(h)
            else:
                for i in range(hi - lo + 1):
                    m[lo + i] = _utf16(dst[1:-1], i)
    for block in re.findall(r"beginbfchar(.*?)endbfchar", cmap, re.S):
        for src, dst in re.findall(_HEX + r"\s*" + _HEX, block):
            m[int(src, 16)] = _utf16(dst)
    return m


def _write_tounicode(m: dict[int, str]) -> bytes:
    out = ["/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
           "/CIDSystemInfo <</Registry(Adobe)/Ordering(UCS)/Supplement 0>> def",
           "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
           "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange"]
    items = sorted(m.items())
    for i in range(0, len(items), 100):               # at most 100 entries per block
        chunk = items[i:i + 100]
        out.append(f"{len(chunk)} beginbfchar")
        out += [f"<{g:04x}> <{s.encode('utf-16-be').hex()}>" for g, s in chunk]
        out.append("endbfchar")
    out += ["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end", ""]
    return "\n".join(out).encode()


def _fix_tounicode(doc: fitz.Document, xref: int, fixes: dict[int, str]) -> None:
    tu = doc.xref_get_key(xref, "ToUnicode")
    if tu[0] == "xref":
        tx = int(tu[1].split()[0])
        m = _read_tounicode(doc.xref_stream(tx).decode("latin1"))
    else:
        tx, m = doc.get_new_xref(), {}
        doc.update_object(tx, "<<>>")
        doc.xref_set_key(xref, "ToUnicode", f"{tx} 0 R")
    if all(m.get(g) == ch for g, ch in fixes.items()):
        return
    m.update(fixes)
    doc.update_stream(tx, _write_tounicode(m))


def _pdf_name(s: str) -> str:
    return "/" + "".join(c if c.isascii() and c.isalnum() or c in "+-_." else
                         "".join(f"#{b:02X}" for b in c.encode()) for c in s)


def _set_font_name(doc: fitz.Document, xref: int, name: str) -> None:
    """Set /BaseFont on a font and its CIDFont, and /FontName on the descriptor."""
    doc.xref_set_key(xref, "BaseFont", _pdf_name(name))
    df = doc.xref_get_key(xref, "DescendantFonts")
    if df[0] == "array":
        dx = int(df[1].strip("[]").split()[0])
        doc.xref_set_key(dx, "BaseFont", _pdf_name(name))
        fd = doc.xref_get_key(dx, "FontDescriptor")
        if fd[0] == "xref":
            doc.xref_set_key(int(fd[1].split()[0]), "FontName", _pdf_name(name))


@dataclass
class TextEdit:
    """What a replacement should leave behind: this text, findable at this bbox."""
    page: int
    text: str
    bbox: tuple[float, float, float, float]


@dataclass
class Saved:
    path: str
    search_failures: list[str] = field(default_factory=list)
    searched: int = 0

    @property
    def search_ok(self) -> bool:
        return not self.search_failures


class OutputExists(Exception):
    """The file(s) a write would create are already on disk; nothing was written."""

    def __init__(self, paths: list[str], suggestion: str):
        self.paths = [str(p) for p in paths]
        self.suggestion = suggestion            # a free name for the main file ("" if none)
        super().__init__("already exists: " + ", ".join(self.paths))


NAME_MAX = 255            # bytes per file name on APFS, HFS+, ext4, exFAT
TMP_RE = re.compile(r"\.pdfrw-[0-9a-f]{8}\.tmp")
TMP_STALE = 3600          # s; older temporary files of ours are leftovers of a crash


class NameTooLong(ValueError):
    """An output file name the file system cannot hold (more than NAME_MAX bytes)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        n = len(os.fsencode(self.path.name))
        super().__init__(f"output file name too long ({n} bytes > {NAME_MAX}): {self.path.name}")


def name_fits(path: Path, reserve: int = 0) -> bool:
    """path's name, plus reserve more bytes, fits in one directory entry."""
    return len(os.fsencode(Path(path).name)) + reserve <= NAME_MAX


def check_name(path: Path) -> None:
    if not name_fits(path):
        raise NameTooLong(path)


def exists(path: Path) -> bool:
    """Path.exists that answers False for a name too long to exist, instead of
    raising ENAMETOOLONG (Python 3.13 only swallows "not found" errors)."""
    return name_fits(path) and Path(path).exists()


def output_path(src: str, suffix: str = "_edited") -> Path:
    p = Path(src)
    return p.with_name(p.stem + suffix + p.suffix)


def _trim(text: str, limit: int) -> str:
    """The longest prefix of text that is at most limit bytes (never splits a character)."""
    while len(os.fsencode(text)) > limit:
        text = text[:-1]
    return text


def next_free(path: Path, reserve: int = 0) -> Path:
    """x_edited.pdf -> x_edited-2.pdf -> x_edited-3.pdf ..., the first that does not exist.
    A name that already ends in -N counts on from there instead of growing -2-2.

    The result always fits NAME_MAX, with reserve bytes to spare (split parts
    append _p<a>-<b>): when the name is too long the stem is shortened, keeping
    a trailing "_edited", so x…x_edited.pdf at 255 bytes suggests x…_edited-2.pdf."""
    path = Path(path)
    m = re.fullmatch(r"(.*)-(\d{1,3})", path.stem)
    stem, n = (m.group(1), int(m.group(2)) + 1) if m else (path.stem, 2)
    head, tail = (stem[:-7], stem[-7:]) if stem.endswith("_edited") else (stem, "")
    while True:
        end = f"{tail}-{n}{path.suffix}"
        room = NAME_MAX - reserve - len(os.fsencode(end))
        h = _trim(head, room) if room > 0 else ""
        if not h and head:
            raise NameTooLong(path.with_name(head + end))
        cand = path.with_name(h + end)
        if not exists(cand):
            return cand
        n += 1


def file_stamp(path: str) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns


def same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)          # also catches Test.pdf vs test.pdf on macOS
    except OSError:
        return False


def _sweep(folder: Path) -> None:
    """Delete our own temporary files older than TMP_STALE in folder: what a
    crash or a hard kill left behind. Anything else is never touched.
    Logs one line (count and file names) when it deleted something."""
    cutoff = time.time() - TMP_STALE
    gone = []
    try:
        for e in os.scandir(folder):
            if TMP_RE.fullmatch(e.name):
                try:
                    if e.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.unlink(e.path)
                        gone.append(e.name)
                except OSError:
                    pass
    except OSError:
        pass
    if gone:
        log.info("swept %d stale temp file(s): %s", len(gone), ", ".join(sorted(gone)))


def write_file(out: Path, write, overwrite: bool | tuple[int, int] = False) -> None:
    """Create out through write(tmp_path): a temporary file next to it, then
    moved into place.

    overwrite: False - an existing out is never touched: os.link fails
    atomically if it exists (raises OutputExists). True - replace whatever is
    there. A file_stamp (size, mtime_ns) - replace out only if it still has
    that stamp, i.e. it is the file we wrote earlier and nobody changed it
    since (raises OutputExists otherwise); if it is gone, create it as for
    False. The stamp is checked right before os.replace; only a change in
    the microseconds between the two can slip through.

    File systems without hard links (exFAT, FAT, some FUSE / network mounts;
    any OSError from os.link other than "exists") fall back to an exclusive
    create of out plus a copy. That copy is not atomic: a crash halfway leaves
    a partial out, and a hard kill can leave the hidden .pdfrw-*.tmp file
    next to it. Both are ours; temporary files older than an hour are swept
    up by the next write to the same folder. An existing file is still never
    touched.

    The temporary name is short and fixed-length, so any out name the file
    system accepts also works for the temporary file. A name it cannot hold
    raises NameTooLong before anything is written."""
    out = Path(out)
    check_name(out)
    _sweep(out.parent)
    tmp = out.with_name(f".pdfrw-{uuid.uuid4().hex[:8]}.tmp")
    try:
        write(str(tmp))
        if isinstance(overwrite, tuple):
            try:
                now = file_stamp(str(out))
            except FileNotFoundError:
                now = None                   # gone meanwhile: create it like a new file
            if now is not None and now != overwrite:
                raise OutputExists([str(out)], str(next_free(out)))     # changed by someone else
            overwrite = now is not None
        if overwrite:
            os.replace(tmp, out)
            return
        try:
            os.link(tmp, out)
            return
        except FileExistsError:
            raise OutputExists([str(out)], str(next_free(out))) from None
        except OSError:
            pass                             # no hard links here: exclusive create below
        try:
            f = open(out, "xb")
        except FileExistsError:
            raise OutputExists([str(out)], str(next_free(out))) from None
        try:
            with f, open(tmp, "rb") as g:
                shutil.copyfileobj(g, f)
        except BaseException:
            out.unlink(missing_ok=True)      # ours: created exclusively above
            raise
    finally:
        tmp.unlink(missing_ok=True)


def save_as_new(doc: fitz.Document, src: str, suffix: str = "_edited",
                edits: list[TextEdit] = (), *, out: str | None = None,
                overwrite: bool | tuple[int, int] = False) -> Saved:
    """Subset fonts, save next to src (or to out), then check every edit can be
    searched. A failed search still leaves the file on disk for inspection.
    Without overwrite an existing file is left alone: raises OutputExists
    (after the work; callers check first when they can). overwrite as in
    write_file. A name too long for the file system raises NameTooLong first."""
    out = Path(out) if out else output_path(src, suffix)
    check_name(out)
    if same_file(out, Path(src)) or out.resolve() == Path(src).resolve():
        raise ValueError(f"refusing to write over the original: {out}")
    names = {f[0]: f[3] for page in doc for f in page.get_fonts()}
    tounicode = {x: doc.xref_get_key(x, "ToUnicode") for x in names}
    doc.subset_fonts()                       # never embed a full 10 MB YaHei
    # subset_fonts rebuilds each font from its file: the name ("MS Mincho Regular")
    # and the ToUnicode (wrong code points again) come back. Glyph ids are kept,
    # so put both back; the new subset tag stays.
    for page in doc:
        for xref, _, _, basefont, *_ in page.get_fonts():
            old = names.get(xref)
            if old and strip_subset_prefix(basefont) != strip_subset_prefix(old):
                tag = basefont[:7] if basefont[6:7] == "+" else ""
                _set_font_name(doc, xref, tag + strip_subset_prefix(old))
            tu = tounicode.get(xref)
            if tu and tu[0] == "xref" and doc.xref_get_key(xref, "ToUnicode") != tu:
                doc.xref_set_key(xref, "ToUnicode", tu[1])
    write_file(out, lambda tmp: doc.save(tmp, garbage=3, deflate=True, use_objstms=1),   # Word packs objects too
               overwrite)
    return Saved(str(out), verify_search(str(out), edits), len(edits))


def verify_search(path: str, edits: list[TextEdit]) -> list[str]:
    """Each edit's text must be found by search on its page, overlapping its bbox."""
    failures = []
    d = fitz.open(path)
    for e in edits:
        needle = e.text.strip()
        if not needle:
            continue
        hits = d[e.page].search_for(needle)
        if not any(fitz.Rect(h).intersects(fitz.Rect(e.bbox)) for h in hits):
            where = "搜得到，但不在改的位置" if hits else "搜不到"
            failures.append(f"第 {e.page + 1} 页：「{needle}」{where}")
    d.close()
    return failures


@dataclass
class Kept:
    """Unedited characters of the original looked up in the saved file."""
    checked: int = 0
    failures: list[str] = field(default_factory=list)
    font_failures: list[str] = field(default_factory=list)      # in place, but in another font
    new_fonts: set[str] = field(default_factory=set)            # what the edits' text was written in

    @property
    def ok(self) -> bool:
        return not self.failures


def _named_fonts(page: fitz.Page, seen: dict[int, tuple[str, set[str]]]) -> dict[str, tuple[str, ...]]:
    """MuPDF's font name in the page's text -> the full /BaseFont (tag stripped) it stands
    for; several when it cuts them the same. MuPDF goes by the CIDFont's name, which may
    not be the font's own (X against X-Identity-H) until save_as_new sets both alike.
    seen: xref -> names, kept from page to page."""
    doc, out = page.parent, defaultdict(set)
    for xref, _, _, basefont, *_ in page.get_fonts(full=True):
        if xref not in seen or xref <= 0:       # 0: written into the page, no number of its own
            names = {basefont}
            df = doc.xref_get_key(xref, "DescendantFonts") if xref > 0 else ("null", "")
            ref = re.search(r"(\d+) 0 R", df[1])
            if ref and df[0] == "xref":                 # the array is an object of its own
                ref = re.search(r"(\d+) 0 R", doc.xref_object(int(ref[1])))
            if ref:
                kind, name = doc.xref_get_key(int(ref[1]), "BaseFont")
                if kind == "name":
                    names.add(name[1:])
            seen[xref] = strip_subset_prefix(basefont), {mupdf_name(n) for n in names}
        full, short = seen[xref]
        for n in short:
            out[n].add(full)
    return {k: tuple(sorted(v)) for k, v in out.items()}


def _font_chars(page: fitz.Page, seen: dict) -> list[tuple]:
    """page_chars, each with its font as a fourth item."""
    fonts = _named_fonts(page, seen)
    out = []
    for b in page.get_text("rawdict")["blocks"]:
        for line in b.get("lines", ()):
            for s in line["spans"]:
                name = strip_subset_prefix(s["font"])
                font = fonts.get(name, (name,))
                out += [(c["c"], tuple(c["origin"]), tuple(c["bbox"]), font) for c in s["chars"]]
    return out


def verify_kept(ref: str, out: str, edits: dict[int, list[tuple[list[Char], list[Glyph]]]],
                fields: set[str] = frozenset()) -> Kept:
    """Every character nobody edited must still be in out, where it was in ref
    (the original, its pages arranged like out's) and in the same font.

    Fonts that share a name in the text cannot be told apart, and the save can change
    which ones do: a character that may be in the same font before and after passes.

    edits: page in out -> what each edit took off and wrote, in order; a cell
    edited again takes off what the edit before wrote, not original text.
    fields: names of the form fields filled in; the text they show may change."""
    res = Kept()
    a, b = fitz.open(ref), fitz.open(out)
    seen_a, seen_b = {}, {}
    try:
        for n in range(max(a.page_count, b.page_count)):
            if n >= a.page_count or n >= b.page_count:
                res.failures.append(f"第 {n + 1} 页：页数对不上")
                continue
            rest = [c for c in _font_chars(a[n], seen_a) if not c[0].isspace()]
            wrote: list[tuple] = []
            for removed, glyphs in edits.get(n, ()):
                wrote, orig = _take(wrote, removed, CHAR_TOL)
                rest, _ = _take(rest, orig, CHAR_TOL)
                wrote += [(g.ch, (g.x, g.y), None, g.piece.font) for g in glyphs]
            res.new_fonts |= {w[3] for w in wrote if not w[0].isspace()}
            if fields:
                boxes = [w.rect for w in a[n].widgets() if w.field_name in fields]
                rest = [c for c in rest if not any(_touch(c[2], r) for r in boxes)]
            res.checked += len(rest)
            now = _font_chars(b[n], seen_b)
            if rest == [c for c in now if not c[0].isspace()]:
                continue                        # the same throughout, as on most pages: nothing to pair
            left, other = _take(now, rest, CHAR_TOL, key=lambda c: (c[0], c[3]))
            other = _take(left, other, CHAR_TOL, fits=lambda w, c: not set(w[3]).isdisjoint(c[3]))[1]
            if not other:
                continue
            lost = _take(now, rest, CHAR_TOL)[1]        # not there in any font
            if lost:
                res.failures.append(f"第 {n + 1} 页：有 {len(lost)} 个没改过的字不见了或挪了位置")
            if len(other) > len(lost):
                res.font_failures.append(f"第 {n + 1} 页：有 {len(other) - len(lost)} 个没改过的字换了字体")
    finally:
        a.close()
        b.close()
    return res


def font_names(path: str) -> list[str]:
    d = fitz.open(path)
    names = {strip_subset_prefix(bf) for page in d for _, _, _, bf, *_ in page.get_fonts(full=True)}
    d.close()
    return sorted(names)


@dataclass
class FontCheck:
    """The fonts of the saved file against the original's. A font that is gone is no
    failure in itself: its only text was edited, or nothing used it."""
    added: list[str]
    removed: list[str]
    failures: list[str]

    @property
    def ok(self) -> bool:
        return not self.failures


def verify_fonts(ref: str, out: str, kept: Kept, new_fonts: set[str] = frozenset()) -> FontCheck:
    """Unedited text is in the font it was in (kept, from verify_kept), new text brought
    no font the original does not have, and the fonts it was to be written in are there.
    new_fonts: those of text added besides the edits."""
    before, after = set(font_names(ref)), set(font_names(out))
    added, removed = sorted(after - before), sorted(before - after)
    failures = list(kept.font_failures)
    if added:
        failures.append(f"多出了原来没有的字体：{'、'.join(added)}")
    absent = sorted((kept.new_fonts | new_fonts) & set(removed))
    if absent:
        failures.append(f"新写的字该用的字体不在文件里：{'、'.join(absent)}")
    return FontCheck(added, removed, failures)
