"""Acceptance check: render both PDFs and report which pages changed.

    python tests/compare_pages.py samples/test.pdf samples/test_edited.pdf --expect 2 [--dpi 72] [--threshold 0]

The output lists each changed page with the bounding box of the change (in
points at 72 dpi), so you can confirm the box is the cell you edited and
nothing else. Exit 1 when the page counts differ, or when --expect is given
(comma-separated page numbers, from 0) and the set of changed pages is not
exactly that. A pixel counts as changed when the grey levels differ by more
than --threshold (default 0: any difference).
The logic lives in pdf_rewrite/compare.py (the server's /save uses it too).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pdf_rewrite.compare import compare  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--expect", help="pages that should change, e.g. 2 or 0,3")
    ap.add_argument("--dpi", type=int, default=72)
    ap.add_argument("--threshold", type=int, default=0)
    args = ap.parse_args()

    c = compare(args.a, args.b, args.dpi, args.threshold)
    ok = c.same_page_count
    if not ok:
        print(f"PAGE COUNT DIFF: {c.page_counts[0]} vs {c.page_counts[1]}")
    for line in c.lines:
        print(line)
    print(f"{len(c.changed)} page(s) changed: {c.changed}")

    if args.expect is not None:
        expect = sorted({int(p) for p in args.expect.split(",") if p.strip()})
        if c.changed != expect:
            print(f"FAIL: expected {expect}, got {c.changed}")
            ok = False
        else:
            print(f"OK: changed pages == expected {expect}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
