"""Page management acceptance (delete, insert, reorder, rotate, merge, split),
driven through the server's HTTP API, then re-checked on the written files.

    python tests/page_accept.py                       # samples/test.pdf, merges itself
    python tests/page_accept.py a.pdf --merge b.pdf   # any PDF; b.pdf is inserted
    python tests/page_accept.py --url http://127.0.0.1:7788   # an already running server

Starts its own server on 127.0.0.1:7791 unless --url is given. Needs a PDF of
at least 4 pages with text on its page index 2 (step 5 splits the n - 1 pages
left after step 2's delete as "1-2, 3-"). Writes <src>_edited.pdf and
split parts next to the source with overwrite: true, replacing the ones from
the last run (samples/ is git-ignored). Exit 1 on any failure.

Steps:
  1. edit a cell on original page 2 (its text reversed: same glyphs, same width)
  2. delete original page 1, rotate the edited page right, move the last page
     first, insert a blank page at position 2, merge --merge at the end
  3. save: ok, page count and order right, compare ok with only the edited
     page changed, edited page rotated 90, every other page's text is its
     source page's text, the blank page is empty
  4. undo merge + blank page, save again: ok
  5. split "1-2, 3-" into two files: page counts add up
  6. delete the edited page itself: save ok, nothing to search for
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pymupdf as fitz

ROOT = Path(__file__).resolve().parent.parent
PY = str(ROOT / ".venv/bin/python") if (ROOT / ".venv/bin/python").exists() else sys.executable
results = []
URL = ""


def step(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def call(method, path, body=None):
    req = urllib.request.Request(URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json"} if body is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
            return json.loads(data) if r.headers.get("content-type", "").startswith("application/json") else data
    except urllib.error.HTTPError as ex:
        sys.exit(f"{method} {path} -> {ex.code}: {ex.read().decode(errors='replace')}")


def start_server(port):
    code = ("import uvicorn; from pdf_rewrite.server import app; "
            f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')")
    proc = subprocess.Popen([PY, "-c", code], cwd=ROOT)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.5)
            return proc
        except OSError:
            time.sleep(0.2)
    proc.kill()
    sys.exit("server did not start")


def texts(path):
    d = fitz.open(path)
    out = [p.get_text().strip() for p in d]
    rot = [p.rotation for p in d]
    d.close()
    return out, rot


def main():
    global URL
    ap = argparse.ArgumentParser()
    ap.add_argument("src", nargs="?", default="samples/test.pdf")
    ap.add_argument("--merge", help="PDF to insert at the end (default: src itself)")
    ap.add_argument("--url")
    ap.add_argument("--port", type=int, default=7791)
    a = ap.parse_args()
    src = str(Path(a.src).resolve())
    merge = str(Path(a.merge or a.src).resolve())
    proc = None
    if a.url:
        URL = a.url.rstrip("/")
    else:
        proc = start_server(a.port)
        URL = f"http://127.0.0.1:{a.port}"
    try:
        run(src, merge)
    finally:
        if proc:
            proc.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


def run(src, merge):
    o = call("POST", "/open", {"path": src, "fresh": True})
    doc, n = o["doc_id"], o["pages"]
    if n < 4:
        sys.exit("need a PDF with at least 4 pages")
    orig_text, orig_rot = texts(src)
    merge_text, _ = texts(merge)
    E, D = 2, 1                          # edited page, deleted page (original numbering)

    # 1. edit
    runs = call("GET", f"/runs/{doc}/{E}")
    r = next((r for r in runs if len(r["text"].strip()) >= 2 and r["text"] != r["text"][::-1]), None)
    if r is None:
        sys.exit(f"page {E} has no run to edit")
    new = r["text"][::-1]
    rep = call("POST", "/replace", {"doc": doc, "page": E, "bbox": r["bbox"], "text": new})
    step("1 edit on original page 2", rep["edits"] == 1, f"{len(new)} chars")

    # 2. page operations (positions are in the current layout)
    lay = call("POST", "/pages/delete", {"doc": doc, "positions": [D]})["layout"]
    pos_e = next(p["pos"] for p in lay if p["src"] == "orig" and p["page"] == E)
    lay = call("POST", "/pages/rotate", {"doc": doc, "positions": [pos_e], "degrees": 90})["layout"]
    m = len(lay)
    order = [m - 1] + list(range(m - 1))
    lay = call("POST", "/pages/move", {"doc": doc, "order": order})["layout"]
    lay = call("POST", "/pages/insert", {"doc": doc, "at": 2})["layout"]
    lay = call("POST", "/pages/insert", {"doc": doc, "at": len(lay), "path": merge})["layout"]
    # [0..n-1] -> delete D=1 -> last page first -> blank at 2 -> merged pages at the end
    want = [n - 1, 0, "blank"] + list(range(2, n - 1)) + [("m", i) for i in range(len(merge_text))]
    got = [p["page"] if p["src"] == "orig" else "blank" if p["src"] == "blank" else ("m", p["page"])
           for p in lay]
    step("2 layout after delete/rotate/move/blank/merge", got == want, f"{len(lay)} pages")
    thumb = call("GET", f"/thumb/{doc}/{next(p['pos'] for p in lay if p['page'] == E and p['src'] == 'orig')}.png?dpi=36")
    pix = fitz.Pixmap(thumb)
    page_e = fitz.open(src)[E].rect
    step("2 thumbnail of the rotated page is turned", (pix.width > pix.height) == (page_e.height > page_e.width),
         f"{pix.width}x{pix.height}")

    # 3. save and re-check the written file independently
    s = call("POST", "/save", {"doc": doc, "overwrite": True})
    out = s["path"]
    pos_e = next(i for i, g in enumerate(got) if g == E)
    step("3 save ok (fonts, search, compare, overlays)", s["ok"], json.dumps(s["compare"]["changed_pages"]))
    step("3 compare: only the edited page changed", s["compare"]["changed_pages"] == [pos_e],
         f"expected [{pos_e}]")
    t, rot = texts(out)
    step("3 page count", len(t) == len(want), f"{len(t)} vs {len(want)}")
    bad = []
    for i, g in enumerate(want):
        if g == "blank":
            if t[i]:
                bad.append(f"{i}: blank page has text")
        elif isinstance(g, tuple):
            if t[i] != merge_text[g[1]]:
                bad.append(f"{i}: not merged page {g[1]}")
        elif g == E:
            if new.strip() not in t[i].replace("\n", ""):
                bad.append(f"{i}: edited text missing")
        elif t[i] != orig_text[g]:
            bad.append(f"{i}: not original page {g}")
    step("3 every page comes from the right place", not bad, "; ".join(bad))
    step("3 edited page rotated 90", rot[pos_e] == (orig_rot[E] + 90) % 360, f"rotation {rot[pos_e]}")

    # 4. undo the merge and the blank page
    call("POST", "/undo", {"doc": doc})
    u = call("POST", "/undo", {"doc": doc})
    s = call("POST", "/save", {"doc": doc, "overwrite": True})
    step("4 undo merge + blank, save ok", s["ok"] and s["pages"] == n - 1 and len(u["layout"]) == n - 1,
         f"{s['pages']} pages")

    # 5. split
    sp = call("POST", "/split", {"doc": doc, "ranges": "1-2, 3-", "overwrite": True})
    counts = [fitz.open(p).page_count for p in sp["parts"]]
    step("5 split into 2 files", sp["ok"] and counts == [2, n - 3], f"{[Path(p).name for p in sp['parts']]} {counts}")

    # 6. delete the edited page itself
    lay = call("GET", f"/layout/{doc}")["pages"]
    pos_e = next(p["pos"] for p in lay if p["src"] == "orig" and p["page"] == E)
    call("POST", "/pages/delete", {"doc": doc, "positions": [pos_e]})
    s = call("POST", "/save", {"doc": doc, "overwrite": True})
    step("6 edited page deleted: save ok, no text to search", s["ok"] and s["search"]["checked"] == 0
         and s["pages"] == n - 2, f"{s['pages']} pages, compare {s['compare']['changed_pages']}")
    call("POST", "/close", {"doc": doc})


if __name__ == "__main__":
    main()
