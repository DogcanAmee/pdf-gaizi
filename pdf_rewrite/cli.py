"""Command-line front end for inspecting and editing PDF text.

  pdf-rewrite fonts   FILE.pdf
  pdf-rewrite runs    FILE.pdf --page 2 [--grep 素食鸡]
  pdf-rewrite check   FILE.pdf --page 2 --run 1 --text "牛肉丸"
  pdf-rewrite replace FILE.pdf --page 2 --run 1 --text "牛肉丸" [--shrink] [--yes] [--overwrite]
"""
from __future__ import annotations

import argparse
import sys

from .fonts import LocalFontIndex, real_chars


def _need_pymupdf():
    try:
        import pymupdf  # noqa: F401
    except ImportError:
        sys.exit("PyMuPDF is not installed. Run: pip install pymupdf")


def cmd_fonts(a):
    _need_pymupdf()
    from . import engine
    doc = engine.open_pdf(a.pdf)
    cache = engine.FontCache(doc)
    print(f"local font index: {len(cache.index)} faces")
    print(f"{'font':32} {'real glyphs':>11}  local full font")
    for name, buf in cache.subset.items():
        n = str(len(cache.subset_chars[name])) if buf else "-"
        lf = cache.local_font(name)
        print(f"{name:32} {n:>11}  {lf.label if lf else 'NOT FOUND'}")


def cmd_runs(a):
    _need_pymupdf()
    from . import engine
    doc = engine.open_pdf(a.pdf)
    for r in engine.list_runs(doc, a.page):
        if a.grep and a.grep not in r.text:
            continue
        x0, y0, *_ = r.bbox
        print(f"[{r.index:3}] {r.size:5.1f}pt @({x0:6.1f},{y0:6.1f}) w={r.width:5.1f} rot={r.angle:3}  "
              f"{r.text!r}   fonts={' + '.join(r.fonts)}")


def _pick(a):
    from . import engine
    doc = engine.open_pdf(a.pdf)
    runs = engine.list_runs(doc, a.page)
    if a.run < 0 or a.run >= len(runs):
        sys.exit(f"page {a.page} has runs 0..{len(runs)-1}")
    info = engine.PageFontInfo(runs)
    cache = engine.FontCache(doc)
    return doc, runs[a.run], info, cache


def _report(run, d):
    print(f"run       : {run.text!r}  fonts={' + '.join(run.fonts)}  size={run.size:.1f}pt width={run.width:.1f}")
    for p in d.pieces:
        how = {"subset": "embedded subset",
               "local": "local full font (same outlines as the original)",
               "none": "NOT FOUND -> D3"}[p.source]
        miss = f"  subset lacks {''.join(p.missing)!r}" if p.missing and not p.error else ""
        print(f"  {p.text!r:10} -> {p.font:20} {how}{miss}")
    print(f"layout    : {d.kept} char(s) kept in place, {sum(len(p.text) for p in d.pieces)} set fresh, delta={d.delta:+.2f}pt")
    if d.errors:                    # a font it cannot tell: no width to measure
        print(f"D4 width  : new=n/a box={d.box_width:.1f}")
    else:
        print(f"D4 width  : new={d.new_width:.1f} box={d.box_width:.1f} -> {'fits' if d.fits else 'TOO WIDE'}")
    for e in d.errors:
        print(f"refused   : {e}")
    print(f"decision  : {'ok' if d.ok else 'blocked'}")


def cmd_check(a):
    _need_pymupdf()
    from . import engine
    doc, run, info, cache = _pick(a)
    _report(run, engine.decide(doc, run, a.text, info, cache))


def _exists(ex):
    print(f"exists    : {', '.join(ex.paths)}")
    print(f"nothing written. Re-run with --overwrite to replace it, or move it aside first"
          + (f" (e.g. to {ex.suggestion}, which is free)." if ex.suggestion else "."))
    sys.exit(3)


def _too_long(ex):
    sys.exit(f"{ex}\nnothing written. Rename the PDF to something shorter and run again.")


def cmd_replace(a):
    _need_pymupdf()
    from . import engine
    out = engine.output_path(a.pdf)
    try:
        engine.check_name(out)
        if engine.exists(out) and not a.overwrite:   # no session here: any existing file is someone else's
            _exists(engine.OutputExists([str(out)], str(engine.next_free(out))))
    except engine.NameTooLong as ex:
        _too_long(ex)
    doc, run, info, cache = _pick(a)
    d = engine.decide(doc, run, a.text, info, cache, shrink=a.shrink)
    _report(run, d)
    if not d.ok:
        sys.exit(f"D3: {'; '.join(d.errors)}. Nothing written." if d.errors else
                 "D3: a needed font is not on this Mac. Install it or change the text. Nothing written.")
    if not d.fits and not a.shrink:
        sys.exit("D4: new text is wider than the original box. Re-run with --shrink or shorten it. Nothing written.")
    if not a.yes:
        if input("D5: write edited copy? [y/N] ").strip().lower() != "y":
            print("aborted, nothing written")
            return
    removed = engine.run_chars(doc, run)
    try:
        used = engine.replace_run(doc, run, d)
    except engine.CannotErase:
        sys.exit("this text overlaps other text too closely to remove it alone. Nothing written.")
    new = engine.run_after(doc, run, d)
    edits = [engine.TextEdit(run.page, a.text, new.bbox if new else run.bbox)]
    try:
        saved = engine.save_as_new(doc, a.pdf, edits=edits, overwrite=a.overwrite)
    except engine.OutputExists as ex:         # appeared while we were working
        _exists(ex)
    except engine.NameTooLong as ex:
        _too_long(ex)
    out = saved.path
    print(f"written   : {out}  (font size used {used:.1f}pt)")
    kept = engine.verify_kept(a.pdf, out, {run.page: [(removed, d.glyphs)]})
    fonts = engine.verify_fonts(a.pdf, out, kept)
    failed = False
    if not fonts.ok:
        print(f"VERIFY FAIL: fonts: {'; '.join(fonts.failures)}  (file kept for inspection)")
        failed = True
    elif fonts.removed:
        print(f"verify    : fonts of all other text unchanged; no longer used, not in the file: {', '.join(fonts.removed)}")
    else:
        print("verify    : font list unchanged")
    if saved.search_ok:
        print(f"verify    : new text found by search ({saved.searched})")
    else:
        print(f"VERIFY FAIL: search: {'; '.join(saved.search_failures)}  (file kept for inspection)")
        failed = True
    if kept.ok:
        print(f"verify    : all other text still in place ({kept.checked} characters)")
    else:
        print(f"VERIFY FAIL: other text: {'; '.join(kept.failures)}  (file kept for inspection)")
        failed = True
    if failed:
        sys.exit(2)


def main(argv=None):
    p = argparse.ArgumentParser(prog="pdf-rewrite")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fonts"); s.add_argument("pdf"); s.set_defaults(fn=cmd_fonts)

    s = sub.add_parser("runs"); s.add_argument("pdf")
    s.add_argument("--page", type=int, default=0); s.add_argument("--grep")
    s.set_defaults(fn=cmd_runs)

    for name, fn in (("check", cmd_check), ("replace", cmd_replace)):
        s = sub.add_parser(name); s.add_argument("pdf")
        s.add_argument("--page", type=int, required=True)
        s.add_argument("--run", type=int, required=True)
        s.add_argument("--text", required=True)
        if name == "replace":
            s.add_argument("--shrink", action="store_true", help="shrink font size to fit the box")
            s.add_argument("--yes", action="store_true", help="skip the D5 prompt")
            s.add_argument("--overwrite", action="store_true",
                           help="replace an existing *_edited.pdf (without it, an existing file stops the run)")
        s.set_defaults(fn=fn)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
