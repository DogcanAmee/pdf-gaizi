"""Build a rotated-text test file: samples/test.pdf has no rotated text at all
(page 0's rotated table is an image), so we add some.

    python tests/make_rotated.py [samples/test.pdf] [samples/test_rot.pdf]

Writes a copy with two runs of "素食蛋" in MS Mincho on page 0's blank left
margin, one at rot=90 and one at rot=270 (if the angle sign were flipped in the
engine, one of the two would come out upside down). The original is not touched.
Then accept with:

    python -m pdf_rewrite.cli runs samples/test_rot.pdf --page 0
    python -m pdf_rewrite.cli replace samples/test_rot.pdf --page 0 --run 1 --text "牛肉丸" --yes
    python tests/compare_pages.py samples/test_rot.pdf samples/test_rot_edited.pdf --expect 0
"""
import sys
from pathlib import Path

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pdf_rewrite import engine  # noqa: E402

TEXT, SIZE = "素食蛋", 11.04          # same size as the page-2 cells; Mincho has all three
SPOTS = [((150, 400), 90), ((220, 400), 270)]   # left of the page-0 image (x >= 274)


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "samples/test.pdf"
    out = sys.argv[2] if len(sys.argv) > 2 else "samples/test_rot.pdf"
    if Path(out).resolve() == Path(src).resolve():
        sys.exit("refusing to overwrite the source")

    doc = engine.open_pdf(src)
    cache = engine.FontCache(doc)
    if not cache.local_font("MS Mincho"):
        sys.exit("MS Mincho not found on this Mac")

    page = doc[0]
    page.insert_font(fontname="mincho", fontbuffer=cache.local_bytes["MS Mincho"])
    for point, rot in SPOTS:
        page.insert_text(point, TEXT, fontsize=SIZE, fontname="mincho", rotate=rot)
    doc.subset_fonts()
    doc.save(out, garbage=3, deflate=True, use_objstms=1)

    for run in engine.list_runs(engine.open_pdf(out), 0):
        print(f"run {run.index}: rot={run.angle:3d}  {run.text!r}")
    print(f"written: {out}")


if __name__ == "__main__":
    main()
