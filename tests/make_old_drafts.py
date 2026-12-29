"""Writes tests/old_drafts.json: drafts as 0.7.0 left them, for test_align_old_draft*.

The PDFs are synthetic (tests/synth.py) and kept in the JSON, compressed, because the
repository refuses *.pdf. The drafts are what the 0.7.0 code itself wrote to its data
folder; only "path" is emptied (the test puts its own copy there). To make it again:

    mkdir /tmp/v070 && git archive 1036221 | tar x -C /tmp/v070
    python tests/make_old_drafts.py /tmp/v070
"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, sys.argv[1])

import pymupdf as fitz  # noqa: E402

import synth  # noqa: E402
import pdf_rewrite  # noqa: E402
from pdf_rewrite import server  # noqa: E402

SIZE = 18.38
COLS = {"hang": (340, 422.3, 500), "align": (60, 170, 280, 390)}
# hang: a number whose space hangs over the right rule. align: a right, a centred and a
# left column, each with a line of another width that tells which it is.
HANG = ("1", "2", "4")
ALIGN = ((0, "right", "35"), (1, "center", "46"), (2, "left", "57"),
         (0, "right", "1290"), (1, "center", "2468"), (2, "left", "1357"))
# Two numbers on one line, both edited. seam: both right-aligned, and the rule between them
# does not reach the right one. facing: the left one left-aligned, no rule between them, so
# they grow towards each other. ruled: a right-aligned table with a full rule between.
# kind -> (rules, each (u, from, to) around the baseline; lines of (u of its left or -right end, dv, text))
PAIRS = {
    "seam": (((60, -28, 28), (140, -15, 28), (186, -28, 28)),
             (((-136, 4, "123"), (-182, 0, "45")), ((-136, 4, "67890"), (-182, 0, "9")))),
    "facing": (((60, -28, 28), (186, -28, 28)),
               (((64, 0, "123"), (-182, 0, "45")), ((64, 0, "67890"), (-182, 0, "9")))),
    "ruled": (((60, -28, 28), (140, -28, 28), (210, -28, 28)),
              (((-136, 0, "123"), (-206, 0, "45")), ((-136, 0, "67890"), (-206, 0, "9")))),
}
MANY = [(str(100 + n), str(10 + n)) for n in range(24)]     # 8 lines of 3 cells
# name -> (PDF, edits made one after the other: text now in the cell, new text, shrink)
CASES = {
    "hang": ("hang", [("1", "7 ")]),
    "hang chain": ("hang", [("1", "7 "), ("7", "8 ")]),
    "hang back": ("hang", [("1", "7 "), ("7", "1 "), ("1", "7 ")]),
    "hang longer": ("hang", [("1", "10")]),
    "hang pages": ("hang", [("1", "7 "), "pages"]),
    "right": ("align", [("35", "7")]),
    "right shrunk": ("align", [("35", "108", True)]),        # 0.7.0 had no room for it
    "center": ("align", [("46", "7")]),
    "left": ("align", [("57", "7")]),
    "neighbours": ("align", [("46", "24680"), ("35", "7"), ("57", "8")]),
    **{f"{kind} {order}": (kind, edits[::step]) for kind in PAIRS
       for edits in ([("123", "1"), ("45", "4")],) for order, step in (("left first", 1), ("right first", -1))},
    "many": ("many", MANY),             # upright only
}


def width(text):
    return fitz.Font("cjk").text_length(text, fontsize=SIZE)


def make_pair(path, kind, angle):
    at = {0: lambda u, v: (u, v), 90: lambda u, v: (v, 700 - u), 270: lambda u, v: (v, u)}[angle]
    down = -1 if angle == 270 else 1
    rules, lines = PAIRS[kind]
    rows = [(*at(u if u > 0 else -u - width(t), 200 + 48 * i + down * dv), t, angle)
            for i, line in enumerate(lines) for u, dv, t in line]
    return synth.lines(path, rows, "0123456789. ", size=SIZE, rules=[
        (*at(u, 200 + 48 * i + down * a), *at(u, 200 + 48 * i + down * b))
        for i in range(len(lines)) for u, a, b in rules])


def make_many(path):
    cols = COLS["align"]
    rows = [(cols[i % 3 + 1] - 4 - width(t), 100 + 40 * (i // 3), t, 0) for i, (t, _) in enumerate(MANY)]
    return synth.lines(path, rows, "0123456789. ", size=SIZE,
                       rules=[(u, 76 + 40 * n, u, 116 + 40 * n) for n in range(8) for u in cols])


def make(path, kind, angle):
    if kind in PAIRS:
        return make_pair(path, kind, angle)
    if kind == "many":
        return make_many(path)
    cols, texts = COLS[kind], []
    if kind == "hang":
        for i, t in enumerate(HANG):
            u = cols[1] - 4.4 - width(t)
            texts += [(i, u, t), (i, u + width(t) + 5.17, " ")]
    else:
        for i, (c, align, t) in enumerate(ALIGN):
            a, b = cols[c], cols[c + 1]
            texts.append((i // 3, {"right": b - 4 - width(t), "left": a + 4,
                                   "center": (a + b - width(t)) / 2}[align], t))
    rows = [{0: (u, v), 90: (v, 700 - u), 270: (v, u)}[angle] + (t, angle)
            for i, u, t in texts for v in (200 + 40 * i,)]
    rules = [{0: (u, v - 24, u, v + 16), 90: (v - 24, 700 - u, v + 16, 700 - u), 270: (v - 16, u, v + 24, u)}[angle]
             for i in sorted({t[0] for t in texts}) for u in cols for v in (200 + 40 * i,)]
    return synth.lines(path, rows, "0123456789. ", rules=rules, size=SIZE)


def main():
    assert pdf_rewrite.__version__ == "0.7.0" and not hasattr(server.Edit(0, (), "", False), "orig_align")
    out = {"made_by": "1036221 (0.7.0)", "pdfs": {}, "cases": []}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp).resolve()
        os.environ["PDF_REWRITE_FONT_DIRS"] = str(synth.font_dir(tmp))
        server.data_dir = tmp / "data"
        for angle in (0, 90, 270):
            for name, (kind, edits) in CASES.items():
                if kind == "many" and angle:
                    continue
                p = make(tmp / f"{kind}-{angle}.pdf", kind, angle)
                raw = p.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                out["pdfs"][sha] = base64.b64encode(zlib.compress(raw, 9)).decode()
                doc = server.open_doc(server.OpenReq(path=str(p), fresh=True))["doc_id"]
                for e in edits:
                    if e == "pages":            # the edited page is now the second of three
                        server.pages_insert(server.InsertReq(doc=doc, at=0))
                        server.pages_insert(server.InsertReq(doc=doc, at=0))
                        server.pages_move(server.MoveReq(doc=doc, order=[1, 2, 0]))
                        continue
                    run = next(r for r in server.runs(doc, 0) if r["text"].strip() == e[0])
                    server.replace(server.ReplaceReq(doc=doc, page=0, bbox=run["bbox"], text=e[1],
                                                      shrink=len(e) > 2))
                s = server.SESSIONS.pop(doc)
                draft = json.loads((server.data_dir / "drafts" / f"{s.draft_id}.json").read_text())
                s.close()
                draft["path"] = draft["out_path"] = ""
                out["cases"].append({"name": name, "angle": angle, "pdf": sha,
                                     "edits": [e for e in edits if e != "pages"], "draft": draft})
    (HERE / "old_drafts.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n")


main()
