"""Synthetic PDFs for tests/test_regress.py. The test creates its own font folder.

The PDFs are written by hand (objects, fonts, content streams), so each one
looks like what a given producer makes, and the bytes are the same on every run:

    table     Word-like: 3 A4 pages, ruled table, Chinese and Latin text, one
              Type0 / CIDFontType2 TrueType subset that keeps its Unicode cmap and
              the full glyph order (Word's "empty slots"), Identity-H, /W, ToUnicode.
              The date cell's text box crosses a table rule (a redaction that
              erased line art would cut it).
    rotated   the same font, one run at rot=90 and one at rot=270
    quartz    macOS-like: a bare CFF font (Type0 / CIDFontType0C, as Quartz embeds
              MinionPro) set with TJ kerning; text stretched with Tz; fake bold
              (Tr 2 + w); two subsets of one font under the same name, without a
              cmap (only ToUnicode says what they draw)
    longname  made by MuPDF itself (insert_text): the font is named "Droid Sans
              Fallback Regular"; with its subset tag, longer than the 31 bytes
              of /BaseFont MuPDF keeps (it reports "Droid Sans Fallback Regu")
    collide   two fonts MuPDF reports under that same cut name
    form      as tests/make_form.py: fields name / paid / city

Fonts are MuPDF's built-in ones, unchanged: Droid Sans Fallback (fitz.Font("cjk"),
CJK and Latin) and Nimbus Sans (fitz.Font("helv"), bare CFF). A PDF names a font
the way PDF producers do when the font has no PostScript name (Droid has none):
its family name without spaces, "DroidSansFallback". Only "longname" uses
MuPDF's own naming.

    make(dirpath, kind) -> Path    font_dir(dirpath) -> Path    font_ok()

Write the files to a temporary directory only (.gitignore refuses *.pdf anyway).
"""
from __future__ import annotations

import io
import zlib
from functools import lru_cache
from pathlib import Path

import pymupdf as fitz
from fontTools import subset as ftsubset
from fontTools.ttLib import TTFont

CJK = "DroidSansFallback"         # how a PDF producer names Droid Sans Fallback
CFF = "NimbusSans-Regular"        # the CFF font's own name
SIZE = 11.0
W, H = 595, 842                   # A4; the layout below is in MuPDF's y-down points

# Characters the tests write must be in the subsets. The tests type 鸭 / 肉 / 牛 /
# 丸 / 块 into cells: a white word list keeps them in the subset, as Word keeps
# every character the document uses. ₩ (U+20A9) and ￦ (U+FFE6) are one glyph in
# Droid: the ToUnicode written for it can name only one of them.
EXTRA = "鸭肉牛丸块₩￦"
# Never drawn: the missing-character test needs a character the subset lacks; Droid itself has it, so a
# local copy of the font can write it.
ABSENT = "園"
# Neither the subset nor Droid has it: refused even with the local font (check_local).
NOWHERE = "🐔"

COLS = [40, 150, 192, 330, 555]           # x of the vertical rules
ROWS = [80, 110, 140, 170]                # y of the horizontal rules (3 rows)
CELLS = [                                 # (page, row, col, text)
    (0, 0, 0, "素食鸡"),
    (0, 0, 1, "鸡鸡"),                    # 37pt: one 鸡 -> 鸡肉 fits, both do not
    (0, 0, 2, "Chicken 鸡 12"),
    (0, 0, 3, "乌鸡蛋"),
    (0, 1, 0, "日期"),
    (0, 1, 3, "牛肉丸 Beef 3"),
    (0, 2, 0, "鸡腿 x2"),
    (0, 2, 3, "备注 ₩5"),
    (2, 0, 0, "鸡翅"),
    (2, 0, 2, "Order 7"),
    (2, 1, 3, "素食鸡 1"),
]
DATE = (0, 195, ROWS[2] + 0.5, "2026-10-09")   # baseline just below the rule at y=140
LONG_LINE = (1, (40, 120), "客户A: 鸡肉 2 箱，牛肉 1 箱")   # no table: free space on the right
# A coloured cell (page 2, row 2, col 0). R, G and B all differ, so swapped channels
# show; each is a multiple of 1/5 = 51/255, so 8-bit values are exact (204, 51, 153).
COLOR_RUN = (2, 2, 0, "红字 Red 6", (0.8, 0.2, 0.6))
HEAD = "合成测试 page "
ROT_TEXT = "素食蛋"
QUARTZ = {                                 # line -> (y, text)
    "kern": (100, "Wave To 2026"),         # CFF, TJ kerning
    "tz": (140, "素食鸡 80%"),             # 80 Tz
    "bold": (180, "描边粗体"),             # 2 Tr, outline 0.4
    "second": (220, "鸭肉牛丸"),           # the second subset of the same font
}
KERN = [("W", 0), ("a", 80), ("ve", 0), (" T", 0), ("o", 60), (" 2026", 0)]   # TJ: gap before each piece
CHARS = ("".join(t for *_, t in CELLS) + DATE[3] + LONG_LINE[2] + COLOR_RUN[3] + HEAD + "0123" + ROT_TEXT
         + EXTRA + "鸡")


# ------------------------------------------------------------- fonts ----

@lru_cache(maxsize=1)
def cjk_bytes() -> bytes:
    return fitz.Font("cjk").buffer


@lru_cache(maxsize=2)
def cff_bytes(builtin: str = "helv") -> bytes:
    return fitz.Font(builtin).buffer


def _subset(chars: str, keep_cmap: bool) -> tuple[bytes, dict[str, int], dict[int, int], int]:
    """A TrueType subset of Droid: (bytes, char -> glyph id, glyph id -> width
    in 1/1000 em, glyph count). Word-like (keep_cmap) keeps every glyph id and the
    cmap; Quartz-like renumbers and drops the cmap."""
    tt = TTFont(io.BytesIO(cjk_bytes()), recalcTimestamp=False)
    upem = tt["head"].unitsPerEm
    opt = ftsubset.Options()
    opt.retain_gids = keep_cmap
    opt.notdef_outline = True
    opt.name_IDs = ["*"]
    opt.layout_features = []
    opt.recalc_timestamp = False
    sub = ftsubset.Subsetter(opt)
    sub.populate(unicodes={ord(c) for c in chars if not c.isspace()} | {0x20})
    sub.subset(tt)
    cmap = tt.getBestCmap()
    gid = {c: tt.getGlyphID(cmap[ord(c)]) for c in set(chars) | {" "}}
    widths = {g: round(tt["hmtx"][tt.getGlyphName(g)][0] * 1000 / upem) for g in set(gid.values())}
    if not keep_cmap:
        del tt["cmap"]
    buf = io.BytesIO()
    tt.save(buf)
    return buf.getvalue(), gid, widths, len(tt.getGlyphOrder())


def font_dir(dirpath: Path) -> Path:
    """A font folder holding Droid Sans Fallback, unchanged, as the local full
    font (PDF_REWRITE_FONT_DIRS / LocalFontIndex point here)."""
    d = Path(dirpath) / "fonts"
    d.mkdir(exist_ok=True)
    (d / "DroidSansFallback.ttf").write_bytes(cjk_bytes())
    return d


def font_ok() -> tuple[bool, str]:
    """Do the built-in fonts have every character the tests need, and not the
    one that must be missing everywhere?"""
    try:
        f, g = fitz.Font(fontbuffer=cjk_bytes()), fitz.Font(fontbuffer=cff_bytes())
    except Exception as ex:
        return False, f"built-in fonts unusable: {ex!r}"
    need = CHARS + ABSENT + "".join(t for _, t in QUARTZ.values() if t != QUARTZ["kern"][1]) + "鸡"
    missing = sorted({c for c in need if not c.isspace() and not f.has_glyph(ord(c))})
    missing += sorted({c for c in QUARTZ["kern"][1] + "Bed" if not c.isspace() and not g.has_glyph(ord(c))})
    if missing:
        return False, f"PyMuPDF {fitz.VersionBind}: built-in fonts lack {''.join(missing)}"
    if f.has_glyph(ord(NOWHERE)):
        return False, f"Droid has {NOWHERE}: the check_local case needs a character it lacks"
    return True, f"Droid Sans Fallback + Nimbus Sans, PyMuPDF {fitz.VersionBind}"


# ------------------------------------------------------------ writer ----

class _Pdf:
    """Just enough of a PDF writer: numbered objects, deflated streams, an xref table."""

    def __init__(self):
        self.objs: list[bytes | None] = []

    def new(self) -> int:
        self.objs.append(None)
        return len(self.objs)

    def put(self, n: int, body: str | bytes) -> int:
        self.objs[n - 1] = body.encode("latin-1") if isinstance(body, str) else body
        return n

    def add(self, body: str | bytes) -> int:
        return self.put(self.new(), body)

    def stream(self, data: bytes, extra: str = "") -> int:
        z = zlib.compress(data, 9)
        return self.add(f"<< /Length {len(z)} /Filter /FlateDecode {extra}>>\nstream\n".encode()
                        + z + b"\nendstream")

    def tobytes(self, root: int) -> bytes:
        out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
        offs = []
        for i, body in enumerate(self.objs, 1):
            offs.append(len(out))
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        x = len(out)
        out += f"xref\n0 {len(self.objs) + 1}\n0000000000 65535 f \n".encode()
        out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
        out += f"trailer\n<< /Size {len(self.objs) + 1} /Root {root} 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()
        return bytes(out)


def _tounicode(m: dict[int, str]) -> bytes:
    lines = ["/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
             "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
             "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
             "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange",
             f"{len(m)} beginbfchar"]
    lines += [f"<{g:04X}> <{u.encode('utf-16-be').hex().upper()}>" for g, u in sorted(m.items())]
    lines += ["endbfchar", "endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"]
    return "\n".join(lines).encode()


class _Cid:
    """A Type0 font over a TrueType subset of Droid."""

    def __init__(self, pdf: _Pdf, tag: str, chars: str, keep_cmap: bool = True):
        data, self.gid, widths, nglyphs = _subset(chars, keep_cmap)
        ff = pdf.stream(data, f"/Length1 {len(data)} ")
        name = f"{tag}+{CJK}"
        fd = pdf.add(f"<< /Type /FontDescriptor /FontName /{name} /Flags 4 /FontBBox [-200 -300 1200 1000] "
                     f"/ItalicAngle 0 /Ascent 1000 /Descent -250 /CapHeight 700 /StemV 80 /FontFile2 {ff} 0 R >>")
        w = " ".join(f"{g} [{widths[g]}]" for g in sorted(widths))
        cid = pdf.add(f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{name} "
                      "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                      f"/FontDescriptor {fd} 0 R /CIDToGIDMap /Identity /DW 1000 /W [{w}] >>")
        uni: dict[int, str] = {}
        for c in dict.fromkeys(chars + " "):      # a shared glyph is named after its first use
            uni.setdefault(self.gid[c], c)
        tu = pdf.stream(_tounicode(uni))
        self.obj = pdf.add(f"<< /Type /Font /Subtype /Type0 /BaseFont /{name} /Encoding /Identity-H "
                           f"/DescendantFonts [{cid} 0 R] /ToUnicode {tu} 0 R >>")

    def hex(self, text: str) -> str:
        return "<" + "".join(f"{self.gid[c]:04X}" for c in text) + ">"


class _CffCid:
    """Nimbus Sans as Quartz embeds a CFF font: Type0 over CIDFontType0 with the bare
    CFF (FontFile3 /CIDFontType0C; not CID-keyed, so CID = glyph id), Identity-H,
    /W and a ToUnicode."""

    def __init__(self, pdf: _Pdf, chars: str, builtin: str = "helv", name: str = CFF):
        data = cff_bytes(builtin)
        f = fitz.Font(fontbuffer=data)
        self.gid = {c: f.has_glyph(ord(c)) for c in dict.fromkeys(chars)}
        ff = pdf.stream(data, "/Subtype /CIDFontType0C ")
        fd = pdf.add(f"<< /Type /FontDescriptor /FontName /{name} /Flags 32 /FontBBox [-200 -300 1100 1000] "
                     f"/ItalicAngle 0 /Ascent 900 /Descent -220 /CapHeight 700 /StemV 80 /FontFile3 {ff} 0 R >>")
        w = " ".join(f"{g} [{round(f.glyph_advance(ord(c)) * 1000)}]" for c, g in sorted(self.gid.items(), key=lambda i: i[1]))
        cid = pdf.add(f"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /{name} "
                      "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                      f"/FontDescriptor {fd} 0 R /DW 500 /W [{w}] >>")
        tu = pdf.stream(_tounicode({g: c for c, g in self.gid.items()}))
        self.obj = pdf.add(f"<< /Type /Font /Subtype /Type0 /BaseFont /{name} /Encoding /Identity-H "
                           f"/DescendantFonts [{cid} 0 R] /ToUnicode {tu} 0 R >>")

    def hex(self, text: str) -> str:
        return "<" + "".join(f"{self.gid[c]:04X}" for c in text) + ">"


def _bt(font: str, x: float, y: float, show: str, size: float = SIZE, pre: str = "",
        matrix: tuple = (1, 0, 0, 1)) -> str:
    """One text object; (x, y) is the baseline start in y-down points. show is a
    string (shown with Tj) or a whole "[...] TJ"."""
    a, b, c, d = matrix
    show = show if show.endswith("TJ") else show + " Tj"
    return f"q BT {pre}/{font} {size:g} Tf {a} {b} {c} {d} {x:g} {H - y:g} Tm {show} ET Q\n"   # q/Q: Tz, Tr do not leak


def _line(x0, y0, x1, y1) -> str:
    return f"0.5 w {x0:g} {H - y0:g} m {x1:g} {H - y1:g} l S\n"


def _write(pdf: _Pdf, pages: list[tuple[str, str]], path: Path) -> None:
    """pages: (content, font resource dict) per page."""
    tree = pdf.new()
    kids = []
    for content, fonts in pages:
        cs = pdf.stream(content.encode("latin-1"))
        kids.append(pdf.add(f"<< /Type /Page /Parent {tree} 0 R /MediaBox [0 0 {W} {H}] "
                            f"/Resources << /Font << {fonts} >> >> /Contents {cs} 0 R >>"))
    pdf.put(tree, f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>")
    root = pdf.add(f"<< /Type /Catalog /Pages {tree} 0 R >>")
    path.write_bytes(pdf.tobytes(root))


def shared_names(path: Path, one: tuple[str, str], two: tuple[str, str], *, use_two: bool = True,
                 indirect: bool = False, first_in: int = 1) -> Path:
    """Lines "AB1234" (font 1), "鸡肉牛丸" (font 3) and "ZXY" (font 2, or left out).
    one, two: (/BaseFont of the font, /BaseFont of its CIDFont): MuPDF goes by the second,
    so two fonts can look like one. indirect: /DescendantFonts is an object of its own.
    first_in: the font the first line is really set in."""
    pdf = _Pdf()
    tags = "AAAAAA", "AAAAAB", "AAAAAC"
    fonts = [_Cid(pdf, t, c) for t, c in zip(tags, ("AB1234", "ZXY", "鸡肉牛丸AB1234"))]
    for f, tag, (name, inner) in zip(fonts, tags, (one, two)):
        raw, cid = pdf.objs[f.obj - 1].decode("latin-1"), f.obj - 2      # as _Cid adds them: CIDFont, ToUnicode, font
        if indirect:
            raw = raw.replace(f"[{cid} 0 R]", f"{pdf.add(f'[{cid} 0 R]')} 0 R")
        pdf.put(f.obj, raw.replace(f"{tag}+{CJK}", f"{tag}+{name}"))
        pdf.put(cid, pdf.objs[cid - 1].decode("latin-1").replace(f"{tag}+{CJK}", f"{tag}+{inner}"))
    c = _bt(f"F{first_in}", 40, 80, fonts[first_in - 1].hex("AB1234")) + _bt("F3", 40, 160, fonts[2].hex("鸡肉牛丸"))
    if use_two:
        c += _bt("F2", 40, 210, fonts[1].hex("ZXY"))
    _write(pdf, [(c, " ".join(f"/F{i} {f.obj} 0 R" for i, f in enumerate(fonts, 1)))], path)
    return path


# ------------------------------------------------------------- kinds ----

def _table(path: Path) -> None:
    pdf = _Pdf()
    f = _Cid(pdf, "AAAAAA", CHARS)
    pages = ["", "", ""]
    for pno in (0, 2):
        pages[pno] += "".join(_line(x, ROWS[0], x, ROWS[-1]) for x in COLS)
        pages[pno] += "".join(_line(COLS[0], y, COLS[-1], y) for y in ROWS)
    for pno, row, col, text in CELLS:
        pages[pno] += _bt("F1", COLS[col] + 3, ROWS[row + 1] - 9, f.hex(text))
    pno, x, y, text = DATE
    pages[pno] += _bt("F1", x, y, f.hex(text))
    pno, (x, y), text = LONG_LINE
    pages[pno] += _bt("F1", x, y, f.hex(text))
    pno, row, col, text, rgb = COLOR_RUN
    pages[pno] += _bt("F1", COLS[col] + 3, ROWS[row + 1] - 9, f.hex(text), pre="%g %g %g rg " % rgb)
    for pno in range(3):
        pages[pno] += _bt("F1", 40, 50, f.hex(f"{HEAD}{pno}"))
    pages[1] += _bt("F1", 40, 800, f.hex(EXTRA + "鸡"), pre="1 1 1 rg ")     # the white word list
    _write(pdf, [(p, f"/F1 {f.obj} 0 R") for p in pages], path)


def _rotated(path: Path) -> None:
    pdf = _Pdf()
    f = _Cid(pdf, "AAAAAB", ROT_TEXT + EXTRA + "鸡" + HEAD + "0")
    c = _bt("F1", 40, 50, f.hex(HEAD + "0"))
    c += _bt("F1", 150, 400, f.hex(ROT_TEXT), matrix=(0, 1, -1, 0))          # rot=90: reads upwards
    c += _bt("F1", 220, 400, f.hex(ROT_TEXT), matrix=(0, -1, 1, 0))          # rot=270
    c += _bt("F1", 40, 800, f.hex(EXTRA + "鸡"), pre="1 1 1 rg ")
    _write(pdf, [(c, f"/F1 {f.obj} 0 R")], path)


def _quartz(path: Path) -> None:
    pdf = _Pdf()
    one = _Cid(pdf, "AAAAAC", QUARTZ["tz"][1] + QUARTZ["bold"][1], keep_cmap=False)
    two = _Cid(pdf, "AAAAAD", QUARTZ["second"][1], keep_cmap=False)
    cff = _CffCid(pdf, QUARTZ["kern"][1] + "Bed")
    y, _ = QUARTZ["kern"]
    tj = " ".join((f"{-gap} " if gap else "") + cff.hex(s) for s, gap in KERN)
    c = _bt("F3", 40, y, f"[{tj}] TJ")
    y, text = QUARTZ["tz"]
    c += _bt("F1", 40, y, one.hex(text), pre="80 Tz ")
    y, text = QUARTZ["bold"]
    c += _bt("F1", 40, y, one.hex(text), pre="2 Tr 0.4 w ")
    y, text = QUARTZ["second"]
    c += _bt("F2", 40, y, two.hex(text))
    _write(pdf, [(c, f"/F1 {one.obj} 0 R /F2 {two.obj} 0 R /F3 {cff.obj} 0 R")], path)


def _longname(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=W, height=H)
    page.insert_font(fontname="cjk", fontbuffer=cjk_bytes())
    page.insert_text((43, 101), "素食鸡", fontname="cjk", fontsize=SIZE)
    page.insert_text((40, 800), "牛肉丸", fontname="cjk", fontsize=SIZE, color=(1, 1, 1))
    doc.subset_fonts()
    # subset_fonts picks a random subset tag: make it fixed, the name stays MuPDF's.
    for x in range(1, doc.xref_length()):
        kind, name = doc.xref_get_key(x, "BaseFont")
        if kind == "name" and "+" in name:
            doc.xref_set_key(x, "BaseFont", "/AAAAAE+" + name.split("+", 1)[1].replace(" ", "#20"))
    doc.save(path, garbage=3, deflate=True, no_new_id=True)
    doc.close()


def _collide(path: Path) -> None:
    """Two fonts MuPDF reports under one cut name, "Droid Sans Fallback Regu":
    "Droid Sans Fallback Regular" and a renamed copy, "Droid Sans Fallback
    Regular Alt" (both subset-tagged; 31 bytes of /BaseFont are kept)."""
    tt = TTFont(io.BytesIO(cjk_bytes()), recalcTimestamp=False)
    for r in tt["name"].names:
        if r.nameID == 2:
            r.string = "Regular Alt"
    buf = io.BytesIO()
    tt.save(buf)
    doc = fitz.open()
    page = doc.new_page(width=W, height=H)
    page.insert_font(fontname="cjk", fontbuffer=cjk_bytes())
    page.insert_font(fontname="alt", fontbuffer=buf.getvalue())
    page.insert_text((43, 101), "素食鸡", fontname="cjk", fontsize=SIZE)
    page.insert_text((43, 141), "乌鸡蛋", fontname="alt", fontsize=SIZE)
    doc.subset_fonts()
    for x in range(1, doc.xref_length()):
        kind, name = doc.xref_get_key(x, "BaseFont")
        if kind == "name" and "+" in name:
            tag = "AAAAAF+" if name.endswith("Alt") else "AAAAAE+"
            doc.xref_set_key(x, "BaseFont", "/" + tag + name.split("+", 1)[1].replace(" ", "#20"))
    doc.save(path, garbage=3, deflate=True, no_new_id=True)
    doc.close()


def _form(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((36, 60), "Order form", fontname="helv", fontsize=16)
    rows = [("Name", fitz.PDF_WIDGET_TYPE_TEXT, "name", (120, 90, 360, 110)),
            ("Paid", fitz.PDF_WIDGET_TYPE_CHECKBOX, "paid", (120, 130, 132, 142)),
            ("City", fitz.PDF_WIDGET_TYPE_COMBOBOX, "city", (120, 160, 360, 180))]
    for label, kind, name, rect in rows:
        page.insert_text((36, rect[3] - 4), label, fontname="helv", fontsize=11)
        w = fitz.Widget()
        w.field_type, w.field_name, w.rect = kind, name, fitz.Rect(rect)
        w.text_font, w.text_fontsize = "Helv", 11
        if name == "city":
            w.choice_values = ["Beijing", "Shanghai", "上海"]
        page.add_widget(w)
    doc.save(path, garbage=3, deflate=True, no_new_id=True)
    doc.close()


def lines(path: Path, rows: list[tuple], extra: str = "", rotate: int = 0, rules: list[tuple] = (),
          size: float = SIZE) -> Path:
    """One page, one line of text per (x, y, text, angle). angle is counter-clockwise, as
    engine.Run.angle. extra: more characters for the font. rules: table lines."""
    pdf = _Pdf()
    f = _Cid(pdf, "AAAAAG", "".join(r[2] for r in rows) + extra)
    turn = {0: (1, 0, 0, 1), 90: (0, 1, -1, 0), 270: (0, -1, 1, 0)}
    c = "".join(_line(*r) for r in rules)
    c += "".join(_bt("F1", x, y, f.hex(text), size, matrix=turn[a]) for x, y, text, a in rows)
    _write(pdf, [(c, f"/F1 {f.obj} 0 R")], path)
    if rotate:
        with fitz.open(str(path)) as d:
            d[0].set_rotation(rotate)
            d.saveIncr()
    return path


MONO = "NimbusMonoPS-Regular"


def two_latin(path: Path, pieces: list[tuple[str, str]], below: list[tuple[str, str]] = ()) -> Path:
    """One line set in several fonts: pieces of ("sans" | "mono" | "cjk", text). A space is
    0.278 em in the sans and 0.6 em in the mono font. below: a second line, 40 pt down."""
    pdf = _Pdf()
    of = lambda k: "".join(t for f, t in [*pieces, *below] if f == k) + " "
    fonts = {"sans": _CffCid(pdf, of("sans")), "mono": _CffCid(pdf, of("mono"), "cour", MONO),
             "cjk": _Cid(pdf, "AAAAAH", of("cjk"))}
    measure = {"sans": fitz.Font("helv"), "mono": fitz.Font("cour"), "cjk": fitz.Font("cjk")}
    used = {k for k, _ in [*pieces, *below]}
    c = ""
    for y, line in ((100, pieces), (140, below)):
        x = 40.0
        for k, text in line:
            c += _bt(k, x, y, fonts[k].hex(text))
            x += measure[k].text_length(text, SIZE)
    _write(pdf, [(c, " ".join(f"/{k} {f.obj} 0 R" for k, f in fonts.items() if k in used))], path)
    return path


def order_book(path: Path, extra: str = "") -> Path:
    """19 pages for tests/ui_accept.py, laid out like a Word order list: a title ending in a
    date first on each page, then a ruled table with "素食鸡 " in its first cell. extra: more
    characters for the font."""
    pdf = _Pdf()
    title, cells = "示例店 - 2026-10-09", ["素食鸡 ", "2 箱", "Chicken 12", "乌鸡蛋"]
    f = _Cid(pdf, "AAAAAJ", title + "".join(cells) + "0123456789" + extra)
    page = _bt("F1", 40, 50, f.hex(title))
    page += "".join(_line(x, ROWS[0], x, ROWS[1]) for x in COLS)
    page += "".join(_line(COLS[0], y, COLS[-1], y) for y in ROWS[:2])
    page += "".join(_bt("F1", x + 3, ROWS[1] - 9, f.hex(t)) for x, t in zip(COLS, cells))
    _write(pdf, [(page, f"/F1 {f.obj} 0 R")] * 19, path)
    return path


KINDS = {"table": _table, "rotated": _rotated, "quartz": _quartz, "longname": _longname, "collide": _collide,
         "form": _form}


def make(dirpath: Path, kind: str) -> Path:
    out = Path(dirpath) / f"synth_{kind}.pdf"
    KINDS[kind](out)
    return out
