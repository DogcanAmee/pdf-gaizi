"""Find & replace acceptance, driven through the server's HTTP API, then
re-checked on the written file.

    python tests/find_accept.py                                  # samples/test.pdf, 鸡 -> 鸭
    python tests/find_accept.py a.pdf --query 鸡 --replacement 鸭
    python tests/find_accept.py --url http://127.0.0.1:7788      # an already running server

Starts its own server on 127.0.0.1:7792 unless --url is given. The query must
occur at least twice in the PDF, and replacing it must fit somewhere. Writes
<src>_edited.pdf next to the source with overwrite: true, replacing the one
from the last run (samples/ is git-ignored). Exit 1 on any failure.

Steps:
  1. /find: hits found, each checked; preview of one hit (nothing kept)
  2. replace every fitting hit but one (skipped on purpose): only those applied
  3. save: ok (fonts, search, compare: exactly the pages of the applied hits)
  4. the written file: replacement found at each applied hit, the skipped hit
     still reads the query
  5. /find again: only the skipped hit (and the non-fitting ones) left
  6. one /undo takes the whole batch back
  7. replacement far too wide (query x 12): non-fitting hits reported, the fitting
     ones still applied (a cell whose hits fit one by one but not together is
     flagged by /find and skipped whole); replacement with a character no font has (🐔): every
     hit marked missing_font, nothing applied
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
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as ex:
        sys.exit(f"{method} {path} -> {ex.code}: {ex.read().decode(errors='replace')}")


def start_server(port):
    code = ("import uvicorn; from pdf_rewrite.server import app; "
            f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')")
    proc = subprocess.Popen([PY, "-c", code], cwd=ROOT)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            return proc
        except Exception:
            time.sleep(0.2)
    proc.kill()
    sys.exit("server did not start")


def ref(h):
    return {k: h[k] for k in ("page", "bbox", "start", "end")}


def main():
    global URL
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf", nargs="?", default=str(ROOT / "samples/test.pdf"))
    ap.add_argument("--query", default="鸡")
    ap.add_argument("--replacement", default="鸭")
    ap.add_argument("--url")
    a = ap.parse_args()
    proc = None
    if a.url:
        URL = a.url.rstrip("/")
    else:
        proc = start_server(7792)
        URL = "http://127.0.0.1:7792"
    try:
        run(a)
    finally:
        if proc:
            proc.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


def run(a):
    src = str(Path(a.pdf).resolve())
    q, rep = a.query, a.replacement
    doc = call("POST", "/open", {"path": src, "fresh": True})["doc_id"]
    body = {"doc": doc, "query": q, "replacement": rep}

    # 1 find + preview
    f = call("POST", "/find", body)
    hits = f["hits"]
    good = [h for h in hits if h["status"] == "ok" and h["together_fits"]]
    step("1 find", len(hits) >= 2 and len(good) >= 2,
         f"{len(hits)} hits on pages {sorted({h['page'] for h in hits})}, {len(good)} fit; "
         + f"{sum(not h['together_fits'] for h in hits)} only one by one; "
         + ", ".join(f"{h['status']}" for h in hits if h["status"] != "ok"))
    if len(good) < 2:
        return
    p = call("POST", "/find/preview", {**body, **ref(good[0])})
    after = call("POST", "/find", body)
    step("1 preview keeps nothing", p["before_png_b64"] and p["after_png_b64"] and p["new_text"] == good[0]["new_text"]
         and len(after["hits"]) == len(hits) and call("GET", f"/layout/{doc}") is not None)

    # 2 replace all fitting but the first
    keep, chosen = good[0], good[1:]
    r = call("POST", "/find/replace", {**body, "hits": [ref(h) for h in chosen]})
    step("2 replace chosen", r["applied"] == len(chosen) and not r["skipped"],
         f"applied {r['applied']} in {r['cells']} cells, skipped {len(r['skipped'])}")

    # 3 save
    s = call("POST", "/save", {"doc": doc, "overwrite": True})
    want = sorted({h["pos"] for h in chosen})
    step("3 save ok", s["ok"], f"fonts_unchanged={s['fonts_unchanged']} search={s['search']['ok']} "
         f"changed={s['compare']['changed_pages']} expected={s['compare']['expected_pages']}")
    step("3 compare = pages of applied hits", s["compare"]["changed_pages"] == want, f"want {want}")

    # 4 the written file
    out = fitz.open(s["path"])
    found = all(any(fitz.Rect(x).intersects(fitz.Rect(h["bbox"])) for x in out[h["pos"]].search_for(rep))
                for h in chosen) if rep.strip() else True
    still = any(fitz.Rect(x).intersects(fitz.Rect(keep["rect"])) for x in out[keep["pos"]].search_for(q))
    out.close()
    step("4 new text searchable at each applied hit", found)
    step("4 skipped hit untouched", still)

    # 5 find again
    left = call("POST", "/find", body)["hits"]
    expect_left = len(hits) - len(chosen) if q not in rep else None
    step("5 find again", expect_left is None or len(left) == expect_left, f"{len(left)} left")

    # 6 one undo takes the batch
    u = call("POST", "/undo", {"doc": doc})
    step("6 undo whole batch", u["edits"] == 0 and u["undone"].get("count") == r["cells"],
         f"undone {u['undone']}")
    step("6 back to all hits", len(call("POST", "/find", body)["hits"]) == len(hits))

    # 7 too wide / missing font
    wide = {**body, "replacement": q * 12}
    w = call("POST", "/find", wide)["hits"]
    bad = [h for h in w if h["status"] == "too_wide"]
    fit = [h for h in w if h["status"] == "ok" and h["together_fits"]]   # cells whose hits don't fit together are skipped whole
    r = call("POST", "/find/replace", {**wide, "hits": [ref(h) for h in w]})
    step("7 too wide reported, fitting ones applied", bad and r["applied"] == len(fit)
         and len(r["skipped"]) == len(w) - len(fit) and all("放不下" in x["reason"] or "缺字体" in x["reason"]
                                                               for x in r["skipped"]),
         f"{len(bad)} too wide, {len(fit)} fit, applied {r['applied']}, skipped {len(r['skipped'])}")
    if r["cells"]:
        call("POST", "/undo", {"doc": doc})
    m = call("POST", "/find", {**body, "replacement": "🐔"})["hits"]
    r = call("POST", "/find/replace", {**body, "replacement": "🐔", "hits": [ref(h) for h in m]})
    step("7 missing font: every hit flagged, nothing applied",
         all(h["status"] == "missing_font" and "🐔" in h["missing"] for h in m) and r["applied"] == 0,
         f"{len(m)} hits, applied {r['applied']}")
    call("POST", "/close", {"doc": doc})


if __name__ == "__main__":
    main()
