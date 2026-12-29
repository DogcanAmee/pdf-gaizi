"""Make an embedded font subset writable, whatever wrote the PDF.

Word embeds TrueType subsets with a Unicode cmap, so PyMuPDF can write with them
directly. Most other producers do not: macOS (Keynote, Pages, Preview, "Save as
PDF"), InDesign, PowerPoint for Mac and friends embed bare CFF (CIDFontType0C,
no cmap at all) or TrueType subsets whose cmap maps the PDF's one-byte codes,
not Unicode. Those load in MuPDF but has_glyph('2') is 0, so nothing can be
written with them and the coverage check sees an empty subset.

Everything needed is in the PDF itself: ToUnicode (or the simple font's
encoding) says which character each code is, the CID / cmap says which glyph,
/W or /Widths say how far each glyph advances. We rebuild the subset as an
sfnt with a Unicode cmap and those widths; the outlines are untouched.
"""
from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass

import pymupdf as fitz
from fontTools.agl import toUnicode
from fontTools.cffLib import CFFFontSet
from fontTools.fontBuilder import FontBuilder
from fontTools.ttLib import TTFont, newTable
from fontTools.ttLib.tables._c_m_a_p import CmapSubtable

_XREF = re.compile(r"(\d+)\s+0\s+R")


def _ref(v: tuple[str, str]) -> int | None:
    m = _XREF.match(v[1]) if v[0] == "xref" else None
    return int(m.group(1)) if m else None


def _array(doc: fitz.Document, xref: int, key: str) -> str | None:
    """The text of an array value, following one indirect reference."""
    t, v = doc.xref_get_key(xref, key)
    if t == "xref":
        v = doc.xref_object(_ref((t, v)), compressed=True)
        t = "array" if v.lstrip().startswith("[") else t
    return v if t == "array" else None


def _numbers(s: str) -> list[float]:
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", s)]


def _cid_widths(doc: fitz.Document, cidfont: int) -> tuple[dict[int, float], float]:
    t, v = doc.xref_get_key(cidfont, "DW")
    if t == "xref":
        v = doc.xref_object(_ref((t, v)), compressed=True).strip()
        t = "float" if re.fullmatch(r"[\d.]+", v) else t
    dw = float(v) if t in ("int", "float") else 1000.0
    w = _array(doc, cidfont, "W")
    out: dict[int, float] = {}
    if w:
        # [c [w1 w2 ...]  c_first c_last w ...]
        for m in re.finditer(r"(\d+)\s*\[([^\]]*)\]|(\d+)\s+(\d+)\s+(-?[\d.]+)", w[1:-1]):
            if m.group(1):
                c = int(m.group(1))
                for i, x in enumerate(_numbers(m.group(2))):
                    out[c + i] = x
            else:
                for c in range(int(m.group(3)), int(m.group(4)) + 1):
                    out[c] = float(m.group(5))
    return out, dw


def _tounicode(doc: fitz.Document, font: int) -> dict[int, str]:
    from .engine import _read_tounicode           # one parser for both directions
    x = _ref(doc.xref_get_key(font, "ToUnicode"))
    if not x:
        return {}
    try:
        return _read_tounicode(doc.xref_stream(x).decode("latin1"))
    except Exception:
        return {}


_ENCODINGS = {"/MacRomanEncoding": "mac_roman", "/WinAnsiEncoding": "cp1252"}


def _simple_unicode(doc: fitz.Document, font: int) -> dict[int, str]:
    """code -> char for a simple font without ToUnicode: base encoding + Differences."""
    t, v = doc.xref_get_key(font, "Encoding")
    base, diffs = "latin1", ""
    if t == "name":
        base = _ENCODINGS.get(v, base)
    elif t in ("dict", "xref"):
        enc = _ref((t, v)) if t == "xref" else None
        get = (lambda k: doc.xref_get_key(enc, k)) if enc else None
        if get:
            be = get("BaseEncoding")
            base = _ENCODINGS.get(be[1], base) if be[0] == "name" else base
            d = get("Differences")
            diffs = d[1] if d[0] == "array" else ""
        else:
            m = re.search(r"/BaseEncoding\s*(/\w+)", v)
            base = _ENCODINGS.get(m.group(1), base) if m else base
            m = re.search(r"/Differences\s*\[([^\]]*)\]", v)
            diffs = m.group(1) if m else ""
    out = {c: bytes([c]).decode(base, "replace") for c in range(32, 256)}
    code = 0
    for tok in re.findall(r"\d+|/[^\s/\[\]]+", diffs):
        if tok[0] == "/":
            u = toUnicode(tok[1:])
            if u:
                out[code] = u
            code += 1
        else:
            code = int(tok)
    return out


def _simple_widths(doc: fitz.Document, font: int) -> dict[int, float]:
    t, v = doc.xref_get_key(font, "FirstChar")
    first = int(v) if t == "int" else 0
    w = _array(doc, font, "Widths")
    return {first + i: x for i, x in enumerate(_numbers(w))} if w else {}


def _has_outline(tt: TTFont, gname: str) -> bool:
    if "glyf" in tt:
        g = tt["glyf"].get(gname)
        return g is not None and g.numberOfContours != 0
    cs = tt["CFF "].cff.topDictIndex[0].CharStrings
    return gname in cs and len(cs[gname].bytecode) > 2


def _otf_from_cff(cff_bytes: bytes) -> TTFont:
    cffset = CFFFontSet()
    cffset.decompile(io.BytesIO(cff_bytes), None)
    top = cffset.topDictIndex[0]
    order = top.charset
    fb = FontBuilder(1000, isTTF=False)
    fb.setupGlyphOrder(list(order))
    tt = fb.font
    table = newTable("CFF ")
    table.cff = cffset
    tt["CFF "] = table
    return tt


def _cid_equals_gid(tt: TTFont) -> dict[str, str]:
    """Renumber a CID-keyed CFF so each glyph's CID is its glyph index.

    MuPDF embeds an OpenType font as CIDFontType0 and writes glyph indices as
    the codes, but a CFF CIDFont is looked up by CID: with the subset's original
    CIDs (17, 18, 21 ...) every glyph would come out blank."""
    top = tt["CFF "].cff.topDictIndex[0]
    order = list(top.charset)
    new = [".notdef" if i == 0 else f"cid{i:05d}" for i in range(len(order))]
    ren = dict(zip(order, new))
    cs = top.CharStrings
    cs.charStrings = {ren[g]: v for g, v in cs.charStrings.items()}
    top.charset = new
    tt["CFF "].cff.fontNames = list(tt["CFF "].cff.fontNames)
    tt.setGlyphOrder(new)
    if "hmtx" in tt:
        tt["hmtx"].metrics = {ren[g]: m for g, m in tt["hmtx"].metrics.items()}
    return ren


def _vmetrics(doc: fitz.Document, font: int) -> tuple[float, float] | None:
    """(Ascent, Descent) from the font's descriptor (the CIDFont's for Type0)."""
    owner = font
    desc = _array(doc, font, "DescendantFonts")
    if desc and _XREF.search(desc):
        owner = int(_XREF.search(desc).group(1))
    fd = _ref(doc.xref_get_key(owner, "FontDescriptor"))
    if not fd:
        return None
    a, d = doc.xref_get_key(fd, "Ascent"), doc.xref_get_key(fd, "Descent")
    if a[0] not in ("int", "float") or d[0] not in ("int", "float") or float(a[1]) <= 0:
        return None
    return float(a[1]), float(d[1])


def _finish(tt: TTFont, name: str, upem: int, cmap: dict[int, str],
            widths: dict[str, float], vmetrics: tuple[float, float] | None = None) -> bytes:
    """Unicode cmap + PDF widths + the tables MuPDF/FreeType want."""
    order = tt.getGlyphOrder()
    fb = FontBuilder(font=tt)
    sub = CmapSubtable.newSubtable(4 if max(cmap, default=0) <= 0xFFFF else 12)
    sub.platformID, sub.platEncID = (3, 1) if sub.format == 4 else (3, 10)
    sub.language, sub.cmap = 0, cmap
    tt["cmap"] = newTable("cmap")
    tt["cmap"].tableVersion, tt["cmap"].tables = 0, [sub]
    if "head" not in tt:
        fb.setupHead(unitsPerEm=upem)
    # Ascent / descent decide the text's box (search hits, selection): keep the
    # PDF's own (FontDescriptor, in 1/1000 em), else the subset's, else a guess.
    if vmetrics:
        asc, dsc = int(round(vmetrics[0] * upem / 1000)), int(round(-vmetrics[1] * upem / 1000))
    elif "hhea" in tt:
        asc, dsc = tt["hhea"].ascent, -tt["hhea"].descent
    else:
        asc, dsc = int(upem * 0.88), int(upem * 0.12)
    asc, dsc = max(asc, 1), max(dsc, 0)
    metrics = {}
    old = tt["hmtx"].metrics if "hmtx" in tt else {}
    for g in order:
        lsb = old.get(g, (0, 0))[1]
        adv = widths.get(g)
        adv = old.get(g, (0, 0))[0] if adv is None else int(round(adv * upem / 1000))
        metrics[g] = (max(adv, 0), lsb)
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=asc, descent=-dsc)
    fb.setupNameTable({"familyName": name, "styleName": "Regular", "psName": re.sub(r"[^\x21-\x7e]", "", name)[:60] or "Embedded"})
    fb.setupOS2(sTypoAscender=asc, sTypoDescender=-dsc, usWinAscent=asc, usWinDescent=dsc)
    fb.setupPost()
    if "maxp" not in tt:
        fb.setupMaxp()
    tt["post"].isFixedPitch = 0                       # see engine._face_bytes
    if "CFF " in tt:
        tt.sfntVersion = "OTTO"
    buf = io.BytesIO()
    tt.save(buf)
    return buf.getvalue()


@dataclass
class Subset:
    data: bytes                       # sfnt with a Unicode cmap
    chars: set[str]                   # what it can draw


def writable_subset(doc: fitz.Document, xref: int, name: str) -> "Subset | None":
    """The font at xref rebuilt with a Unicode cmap, or None when it cannot be rebuilt (Type3, a non-Identity CMap, ...)."""
    try:
        return _writable(doc, xref, name)
    except Exception:
        return None


def with_pdf_widths(doc: fitz.Document, xref: int, buf: bytes) -> bytes:
    """A Word subset with its advance widths put back.

    Word zeroes them in the font file and keeps them only in the PDF (/W or
    /Widths). Written as is, the new text has zero-width characters: they cannot
    be found, selected or edited again. Only zero widths are filled in; a font
    that has its widths (or cannot be read) comes back unchanged."""
    try:
        tt = TTFont(io.BytesIO(buf))
        cmap, metrics = tt.getBestCmap() or {}, tt["hmtx"].metrics
        widths: dict[str, float] = {}
        if doc.xref_get_key(xref, "Subtype")[1] == "/Type0":
            cid = int(_XREF.search(_array(doc, xref, "DescendantFonts")).group(1))
            if doc.xref_get_key(xref, "Encoding")[1] != "/Identity-H" \
                    or doc.xref_get_key(cid, "CIDToGIDMap")[0] == "xref":
                return buf
            order = tt.getGlyphOrder()
            listed, default = _cid_widths(doc, cid)         # /W leaves out what /DW says
            widths = {g: listed.get(c, default) for c, g in enumerate(order)}
        else:
            uni = _simple_unicode(doc, xref)
            for code, w in _simple_widths(doc, xref).items():
                if len(uni.get(code, "")) == 1 and ord(uni[code]) in cmap:
                    widths[cmap[ord(uni[code])]] = w
        upem = tt["head"].unitsPerEm
        fill = {g: int(round(w * upem / 1000)) for g, w in widths.items()
                if w > 0 and g in metrics and metrics[g][0] == 0}
        if not fill:
            return buf
        for g, w in fill.items():
            metrics[g] = (w, metrics[g][1])
        if "post" in tt:
            tt["post"].isFixedPitch = 0               # see engine._face_bytes
        out = io.BytesIO()
        tt.save(out)
        return out.getvalue()
    except Exception:
        return buf


def without_width(buf: bytes, chars: set[str]) -> set[str]:
    """The characters of chars the font gives no width. Written, they would pile up on
    the next one. Combining and format characters have none by nature: not counted."""
    font = fitz.Font(fontbuffer=buf)
    return {c for c in chars if unicodedata.category(c) not in ("Mn", "Me", "Cf")
            and font.glyph_advance(ord(c)) <= 0.001}


def _writable(doc: fitz.Document, xref: int, name: str) -> "Subset | None":
    _, ext, _, buf = doc.extract_font(xref)
    if not buf:
        return None
    subtype = doc.xref_get_key(xref, "Subtype")[1]
    to_uni = _tounicode(doc, xref)
    code_gid: dict[int, str] = {}
    widths: dict[str, float] = {}
    if subtype == "/Type0":
        if doc.xref_get_key(xref, "Encoding")[1] != "/Identity-H":
            return None
        desc = _array(doc, xref, "DescendantFonts")
        cid = int(_XREF.search(desc).group(1)) if desc and _XREF.search(desc) else None
        if not cid:
            return None
        cid_w, dw = _cid_widths(doc, cid)
        if buf[:4] in (b"\x00\x01\x00\x00", b"true", b"OTTO"):
            tt = TTFont(io.BytesIO(buf))
            order = tt.getGlyphOrder()
            c2g = doc.xref_get_key(cid, "CIDToGIDMap")
            gmap = None
            if c2g[0] == "xref":
                raw = doc.xref_stream(_ref(c2g))
                gmap = [int.from_bytes(raw[i:i + 2], "big") for i in range(0, len(raw) - 1, 2)]
            if "CFF " in tt:                      # OpenType CFF: CID -> glyph via its charset
                cids = {int(g[3:]) if g.startswith("cid") and g[3:].isdigit() else i: g
                        for i, g in enumerate(order)}
                gid_of = lambda c: cids.get(c)
            else:
                def gid_of(c):
                    gi = c if gmap is None else (gmap[c] if c < len(gmap) else None)
                    return order[gi] if gi is not None and gi < len(order) else None
        else:                                     # bare CFF (CIDFontType0C)
            tt = _otf_from_cff(buf)
            order = tt.getGlyphOrder()
            top = tt["CFF "].cff.topDictIndex[0]
            if hasattr(top, "ROS"):               # CID-keyed: glyph names are cidNNNNN
                cids = {int(g[3:]): g for g in order if g.startswith("cid") and g[3:].isdigit()}
                gid_of = cids.get
            else:                                 # CID == GID
                gid_of = lambda c: order[c] if c < len(order) else None
        for code in set(to_uni) | set(cid_w):
            g = gid_of(code)
            if g is None:
                continue
            code_gid[code] = g
            widths[g] = cid_w.get(code, dw)
    elif subtype == "/TrueType" and buf[:4] in (b"\x00\x01\x00\x00", b"true"):
        tt = TTFont(io.BytesIO(buf))
        to_uni = to_uni or _simple_unicode(doc, xref)
        sw = _simple_widths(doc, xref)
        tables = {(t.platformID, t.platEncID): t.cmap for t in tt["cmap"].tables} if "cmap" in tt else {}
        for code in set(to_uni) | set(sw):
            g = None
            if (3, 0) in tables:
                g = tables[(3, 0)].get(0xF000 + code) or tables[(3, 0)].get(code)
            if g is None and (1, 0) in tables:
                g = tables[(1, 0)].get(code)
            if g is None and (3, 1) in tables and code in to_uni and len(to_uni[code]) == 1:
                g = tables[(3, 1)].get(ord(to_uni[code]))
            if g is None:
                continue
            code_gid[code] = g
            if code in sw:
                widths[g] = sw[code]
    else:
        return None

    if "CFF " in tt and hasattr(tt["CFF "].cff.topDictIndex[0], "ROS"):
        ren = _cid_equals_gid(tt)
        code_gid = {c: ren[g] for c, g in code_gid.items()}
        widths = {ren[g]: w for g, w in widths.items()}
    cmap: dict[int, str] = {}
    chars: set[str] = set()
    for code, g in sorted(code_gid.items()):
        u = to_uni.get(code)
        if not u or len(u) != 1 or ord(u) in cmap or g in cmap.values() and not u.isspace():
            continue                              # one character per glyph: ToUnicode stays exact
        if u.isspace() or _has_outline(tt, g):
            cmap[ord(u)] = g
            chars.add(u)
    if 0x20 not in cmap and widths.get(cmap.get(0x09), 0) > 0:
        # macOS ("Save as PDF") names the space glyph U+0009 in ToUnicode; MuPDF
        # reads it back as a space, so that is the character it has to write.
        cmap[0x20] = cmap.pop(0x09)
        chars = chars - {"\t"} | {" "}
    if not chars:
        return None
    upem = tt["head"].unitsPerEm if "head" in tt else 1000
    return Subset(_finish(tt, name, upem, cmap, widths, _vmetrics(doc, xref)), chars)
