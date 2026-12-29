"""Font subset coverage and local full-font lookup.

Pure fontTools; no PyMuPDF dependency, so it can be tested on its own.
"""
from __future__ import annotations

import glob
import io
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from fontTools.ttLib import TTFont, TTCollection

SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")

# Where to look for full fonts on this Mac. Office ships its own copy of
# the Windows fonts (YaHei, SimSun, MS Mincho, Cambria, Calibri ...).
DEFAULT_FONT_DIRS = [
    "~/Library/Fonts",
    "/Library/Fonts",
    "/System/Library/Fonts",
    "/System/Library/Fonts/Supplemental",
    "/Applications/Microsoft Word.app/Contents/Resources/DFonts",
    "/Applications/Microsoft Excel.app/Contents/Resources/DFonts",
    "/Applications/Microsoft PowerPoint.app/Contents/Resources/DFonts",
    # macOS keeps many system fonts (PingFang, Songti, Hiragino ...) as
    # "mobile assets", outside /System/Library/Fonts. Keynote / Pages / Preview
    # PDFs use them.
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font*",
]


def strip_subset_prefix(basefont: str) -> str:
    """'BCDJEE+MicrosoftYaHei' -> 'MicrosoftYaHei'. Also drops a leading '/'."""
    return SUBSET_PREFIX.sub("", basefont.lstrip("/"))


def norm(name: str) -> str:
    """Normalise a font name for exact matching: drop spaces, hyphens, case."""
    return re.sub(r"[\s\-_,]+", "", name).lower()


# ---------------------------------------------------------------- subset coverage ----

def real_chars(font_bytes: bytes) -> set[str]:
    """Characters this (subset) font can draw: those with an outline, and blanks.

    Word-exported subsets keep the full glyph order (30k empty slots) and a
    cmap that still names them, so counting cmap entries overstates what is
    usable by orders of magnitude. We count only glyphs with contours. A space
    never has one: it counts when the font knows how wide it is.
    """
    tt = TTFont(io.BytesIO(font_bytes), lazy=True)
    cmap = tt.getBestCmap() or {}
    if not cmap:
        return set()
    hmtx = tt["hmtx"].metrics if "hmtx" in tt else {}
    usable: set[str] = {chr(cp) for cp, gname in cmap.items() if chr(cp).isspace()
                        and gname != ".notdef" and hmtx.get(gname, (0, 0))[0] > 0}
    if "glyf" in tt:
        glyf = tt["glyf"]
        for cp, gname in cmap.items():
            g = glyf.get(gname)
            if g is None:
                continue
            # numberOfContours > 0: simple glyph; -1: composite. 0: empty.
            if g.numberOfContours != 0:
                usable.add(chr(cp))
    elif "CFF " in tt:
        cs = tt["CFF "].cff.topDictIndex[0].CharStrings
        for cp, gname in cmap.items():
            if gname in cs and len(cs[gname].bytecode) > 2:  # > bare endchar
                usable.add(chr(cp))
    return usable


@dataclass
class Coverage:
    ok: list[str]
    missing: list[str]

    @property
    def complete(self) -> bool:
        return not self.missing


def check_coverage(font_bytes: bytes, text: str) -> Coverage:
    have = real_chars(font_bytes)
    ok, missing = [], []
    for ch in text:
        (ok if ch in have else missing).append(ch)
    # de-duplicate, keep order
    return Coverage(list(dict.fromkeys(ok)), list(dict.fromkeys(missing)))


# ---------------------------------------------------------------- local fonts ----

@dataclass
class LocalFont:
    path: str
    index: int            # face index inside a .ttc, 0 for .ttf/.otf
    family: str
    subfamily: str
    psname: str
    keys: set[str] = field(default_factory=set)

    @property
    def label(self) -> str:
        return f"{self.family} {self.subfamily} ({Path(self.path).name}#{self.index})"


def _names(tt: TTFont) -> tuple[str, str, str]:
    name = tt["name"]
    def get(nid: int) -> str:
        rec = name.getDebugName(nid)
        return rec or ""
    # nameID 16/17 are the typographic family/subfamily (preferred when present)
    family = get(16) or get(1)
    sub = get(17) or get(2)
    ps = get(6)
    return family, sub, ps


def _keys_for(family: str, sub: str, ps: str) -> set[str]:
    keys = set()
    if ps:
        keys.add(norm(ps))
    if family:
        keys.add(norm(family) if norm(sub) in ("", "regular", "normal", "book") else norm(family + sub))
        keys.add(norm(family + sub))
        # 'ArialMT' in PDFs == Arial Regular
        if norm(sub) in ("", "regular", "normal"):
            keys.add(norm(family) + "mt")
    return keys


class LocalFontIndex:
    """Scan font directories once; look up by the name a PDF uses."""

    def __init__(self, dirs: list[str] | None = None):
        # PDF_REWRITE_FONT_DIRS (":"-separated) replaces the defaults, e.g. to see
        # how the app behaves on a Mac without Office.
        env = os.environ.get("PDF_REWRITE_FONT_DIRS")
        dirs = dirs or (env.split(os.pathsep) if env is not None else DEFAULT_FONT_DIRS)
        self.dirs = [g for d in dirs if d for g in sorted(glob.glob(os.path.expanduser(d))) or [os.path.expanduser(d)]]
        self.fonts: list[LocalFont] = []
        self._by_key: dict[str, LocalFont] = {}
        self._scan()

    def _scan(self) -> None:
        for d in self.dirs:
            if not os.path.isdir(d):
                continue
            for root, _, files in os.walk(d):
                for fn in files:
                    if not fn.lower().endswith((".ttf", ".otf", ".ttc")):
                        continue
                    p = os.path.join(root, fn)
                    try:
                        self._add_file(p)
                    except Exception:
                        continue  # unreadable or exotic font; skip

    def _add_file(self, p: str) -> None:
        if p.lower().endswith(".ttc"):
            coll = TTCollection(p, lazy=True)
            faces = list(enumerate(coll.fonts))
        else:
            faces = [(0, TTFont(p, lazy=True))]
        for i, tt in faces:
            fam, sub, ps = _names(tt)
            lf = LocalFont(p, i, fam, sub, ps, _keys_for(fam, sub, ps))
            self.fonts.append(lf)
            for k in lf.keys:
                self._by_key.setdefault(k, lf)

    def find(self, pdf_basefont: str) -> LocalFont | None:
        """Exact match only. No fuzzy matching: a wrong font is worse than none."""
        name = strip_subset_prefix(pdf_basefont)
        return self._by_key.get(norm(name))

    def __len__(self) -> int:
        return len(self.fonts)
