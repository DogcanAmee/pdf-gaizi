"""Save acceptance: writing never replaces a file that was already on disk
unless asked to, and a split whose save check fails writes no parts. Calls the server's route functions in this process (no HTTP),
on a copy of the PDF in a temporary directory, so samples/ is not touched.

    python tests/save_guard_accept.py                 # samples/test.pdf
    python tests/save_guard_accept.py some.pdf        # any PDF with at least 2 pages

Steps (the copy is called x.pdf):
  1. x_edited.pdf already there -> /save 409, exists = it, suggestion x_edited-2.pdf,
     its bytes unchanged
  2. out_name x_edited-2.pdf -> written; /save again -> no prompt, writes -2 again
  3. -2 changed by another program (one byte appended) -> /save 409
  4. overwrite -> written
  5. /split "1-1, 2-" with the _p1 part already there -> 409, the other part
     not written, the main file not rewritten
  6. out_name "../x.pdf" or the original's own name -> 422
  7. race: a file with the new name appears while /save replays -> 409, kept,
     and the session's output name does not move to it
  8. race: a part appears while /split replays -> 409, kept; once it is moved
     away, the retry does not ask about the part this split already wrote
  9. out_name "a..b.pdf" -> written (".." only matters as a path part, and "/" is refused)
 10. long names: 254-byte out_name -> written (the temporary name is short);
     256 bytes -> 422; a main name whose split parts would be too long -> 422,
     nothing written
     10b. outputs of 254 and 255 bytes already there (another program's): /save
     -> 409 (not 500) with a suggestion that fits in 255 bytes; saving as it works
 11. a save that fails (500) does not move the session's output name
 12. CLI replace without --overwrite onto an existing x_edited.pdf -> exit 3, bytes
     unchanged, a free name suggested
 13. a file system without hard links (os.link -> EPERM, ENOSYS, EINVAL ...): the
     exclusive-create fallback still refuses an existing file and creates a new one
 14. engine.save_as_new without overwrite onto an existing file -> OutputExists, bytes unchanged
 15. CLI replace --overwrite onto the existing file -> written (needs the PDF's
     fonts on this machine: it rewrites run 0 of page 0 with its own text; exit 2,
     "VERIFY FAIL" with the file written, also counts)
 16. save-as of a 254-byte name that exists -> 409, suggestion made from that
     name (not from the session's default), fits in 255 bytes
 17. out_name with a lone surrogate, a newline or DEL -> 422
 18. race: this session's own file changed by another program during the /save
     replay -> 409, their change kept
 19. the same for a split part of ours -> 409, kept
 20. CLI on a PDF whose *_edited.pdf name would exceed 255 bytes -> clean error
     (no traceback), nothing written
 21. CLI with an existing 255-byte *_edited.pdf -> exit 3, a free name that fits
 22. CLI on a ~240-byte PDF name -> written (as 15)
 23. a write sweeps our own .pdfrw-*.tmp files older than an hour from the
     folder and logs exactly one line (count, names); fresh ones and other
     files are left alone; a write with nothing to sweep logs nothing
 24. One edit, then the save check fails (engine.verify_search forced to
     fail) -> /split "1-1, 2-" answers 200 with ok false, split.done false,
     parts [], stale_parts []; no part on disk, the main file is (kept for inspection)
 25. the check restored -> /split again: split.done true, part page counts right
     (needs the PDF's fonts on this machine, like 15)
 26. the save check fails again -> not split; 25's parts are listed in
     stale_parts and in the reason, and left as they were
 27. a part comes out with the wrong page count (insert_pdf made to drop a
     page) -> 200, split.done false, reason names it, parts []; 25's parts
     not touched
 28. _check_parts reads parts back: wrong page count and unreadable file are
     reported, good parts give nothing
Exit 1 on any failure.

run(pdf) does the same from Python and returns (name, ok, detail) per step
(tests/test_regress.py calls it on a synthetic PDF).
"""
import argparse
import errno
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from pdf_rewrite import engine, pages, server  # noqa: E402

results = []          # (name, ok, detail) of the run in progress
_echo = True


def step(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    if _echo:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def status(fn, *args):
    """(status code, body): 200 and the answer, the HTTPException's code and detail,
    or 500 and the error for anything else (what the client would get)."""
    try:
        return 200, fn(*args)
    except HTTPException as ex:
        return ex.status_code, ex.detail
    except Exception as ex:
        return 500, repr(ex)[:200]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf", nargs="?", default=str(ROOT / "samples/test.pdf"))
    a = ap.parse_args()
    res = run(Path(a.pdf), echo=True)
    print(f"{sum(ok for _, ok, _ in res)}/{len(res)} passed")
    sys.exit(0 if all(ok for _, ok, _ in res) else 1)


def run(pdf: Path, echo: bool = False) -> list[tuple[str, bool, str]]:
    """Every step above on a copy of pdf in a temporary directory: (name, ok, detail)
    per step. echo prints each step as it finishes (the command line does)."""
    global results, _echo
    results, _echo = [], echo
    with tempfile.TemporaryDirectory() as tmp:        # temporary copy of the input PDF, deleted on exit
        steps(Path(pdf).resolve(), Path(tmp).resolve())   # /var -> /private/var on macOS
    return results


def steps(pdf, d):
    x = d / "x.pdf"
    shutil.copyfile(pdf, x)
    out, out2 = d / "x_edited.pdf", d / "x_edited-2.pdf"
    doc = server.open_doc(server.OpenReq(path=str(x)))["doc_id"]
    n = server.SESSIONS[doc].pages
    try:
        # 1 -----------------------------------------------------------
        out.write_bytes(b"someone else's file\n")
        theirs = sha(out)
        code, body = status(server.save, server.SaveReq(doc=doc))
        step("1 existing x_edited.pdf -> 409, suggestion -2, bytes unchanged",
             code == 409 and body["exists"] == [str(out)] and body["suggestion"] == str(out2)
             and sha(out) == theirs and not out2.exists(), f"{code} {body if code != 200 else ''}")

        # 2 -----------------------------------------------------------
        code, body = status(server.save, server.SaveReq(doc=doc, out_name="x_edited-2.pdf"))
        first = code == 200 and body["path"] == str(out2) and body["ok"]
        code2, body2 = status(server.save, server.SaveReq(doc=doc))
        step("2 out_name -2 written; next /save goes to -2 without asking",
             first and code2 == 200 and body2["path"] == str(out2) and sha(out) == theirs,
             f"{code} {code2} {body2.get('path') if code2 == 200 else body2}")

        # 3 -----------------------------------------------------------
        with open(out2, "ab") as f:
            f.write(b"\n")
        changed = sha(out2)
        code, body = status(server.save, server.SaveReq(doc=doc))
        step("3 -2 changed by another program -> 409", code == 409 and body["exists"] == [str(out2)]
             and sha(out2) == changed, f"{code} {body if code != 200 else ''}")

        # 4 -----------------------------------------------------------
        code, body = status(server.save, server.SaveReq(doc=doc, overwrite=True))
        step("4 overwrite -> written", code == 200 and body["path"] == str(out2) and sha(out2) != changed
             and body["ok"], f"{code}")

        # 5 -----------------------------------------------------------
        rng = pages.parse_ranges("1-1, 2-", n)
        p1, p2 = pages.part_paths(str(out2), rng)
        p1.write_bytes(b"an old part\n")
        theirs1, main = sha(p1), sha(out2)
        code, body = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        step("5 split with _p1 existing -> 409, nothing written",
             code == 409 and body["exists"] == [str(p1)] and sha(p1) == theirs1 and not p2.exists()
             and sha(out2) == main, f"{code} {body if code != 200 else ''} {p2.name} exists={p2.exists()}")

        # 6 -----------------------------------------------------------
        before = sorted(os.listdir(d))
        c1, _ = status(server.save, server.SaveReq(doc=doc, out_name="../x.pdf"))
        c2, _ = status(server.save, server.SaveReq(doc=doc, out_name="x.pdf"))
        c3, _ = status(server.save, server.SaveReq(doc=doc, out_name=".x.pdf"))
        step("6 out_name ../x.pdf, x.pdf, .x.pdf -> 422", (c1, c2, c3) == (422, 422, 422)
             and sorted(os.listdir(d)) == before and sha(x) == sha(pdf), f"{c1} {c2} {c3}")

        s = server.SESSIONS[doc]
        replay = s.build

        # 7 -----------------------------------------------------------
        race = d / "race.pdf"
        def build_then_create():
            race.write_bytes(b"THEIRS, created during the replay\n")
            return replay()
        s.build = build_then_create
        try:
            code, body = status(server.save, server.SaveReq(doc=doc, out_name=race.name))
        finally:
            s.build = replay
        step("7 file appears during /save replay -> 409, kept, output name unchanged",
             code == 409 and race.read_bytes() == b"THEIRS, created during the replay\n"
             and s.out_path == out2, f"{code} {body if code != 200 else ''}")

        # 8 -----------------------------------------------------------
        p1.unlink()                                  # step 5's stand-in: lives in our temp dir
        def build_then_part():
            p2.write_bytes(b"THEIRS part\n")
            return replay()
        s.build = build_then_part
        try:
            code, body = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        finally:
            s.build = replay
        p2_theirs = p2.read_bytes() == b"THEIRS part\n"
        p2.unlink()                                  # stand-in for the user moving it away
        c_retry, _ = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        step("8 part appears during /split replay -> 409, kept; retry does not ask about _p1",
             code == 409 and str(p2) in body["exists"] and p2_theirs and c_retry == 200,
             f"{code} {body if code != 200 else ''}")

        # 9 -----------------------------------------------------------
        code, body = status(server.save, server.SaveReq(doc=doc, out_name="a..b.pdf"))
        step("9 out_name a..b.pdf -> written", code == 200 and Path(body["path"]) == d / "a..b.pdf",
             f"{code} {body if code != 200 else ''}")

        # 10 -----------------------------------------------------------
        name254 = "y" * 250 + ".pdf"
        c1, b1 = status(server.save, server.SaveReq(doc=doc, out_name=name254))
        c2, _ = status(server.save, server.SaveReq(doc=doc, out_name="z" * 252 + ".pdf"))
        c3, _ = status(server.save, server.SaveReq(doc=doc, out_name="鸡" * 84 + ".pdf"))   # 256 bytes
        before = sorted(os.listdir(d))
        c4, _ = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))       # parts > 255
        step("10 254-byte name written; 256-byte names and too-long parts -> 422",
             c1 == 200 and (d / name254).exists() and (c2, c3, c4) == (422, 422, 422)
             and sorted(os.listdir(d)) == before, f"{c1} {c2} {c3} {c4}")

        # 10b ----------------------------------------------------------
        ok10b, info = [], []
        for nbytes in (254, 255):
            src = d / ("y" * (nbytes - len("_edited.pdf")) + ".pdf")
            shutil.copyfile(x, src)
            default = engine.output_path(str(src))
            default.write_bytes(b"another program's file\n")
            theirs10 = sha(default)
            ldoc = server.open_doc(server.OpenReq(path=str(src)))["doc_id"]
            try:
                c, b = status(server.save, server.SaveReq(doc=ldoc))
                sug = Path(b["suggestion"]) if c == 409 and b.get("suggestion") else None
                c2, b2 = (status(server.save, server.SaveReq(doc=ldoc, out_name=sug.name)) if sug
                          else (None, None))
            finally:
                server.close(server.DocReq(doc=ldoc))
            fits = bool(sug) and len(os.fsencode(sug.name)) <= 255
            ok10b.append(c == 409 and fits and c2 == 200 and sha(default) == theirs10
                         and sug.name.endswith("_edited-2.pdf"))
            info.append(f"{nbytes}B: {c} -> {len(os.fsencode(sug.name)) if sug else 0}B {c2}")
            for f in (src, default, sug):              # both shorten to the same -2 name
                if f:
                    f.unlink(missing_ok=True)
        step("10b existing 254/255-byte outputs -> 409, suggestion fits, save-as works", all(ok10b),
             "; ".join(info))

        # 11 -----------------------------------------------------------
        was = s.out_path
        def disk_full(*_, **__):
            raise OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(server.engine, "save_as_new", disk_full):
            try:
                server.save(server.SaveReq(doc=doc, out_name="elsewhere.pdf"))
                failed = False
            except OSError:
                failed = True
        step("11 failed save keeps the output name", failed and s.out_path == was
             and not (d / "elsewhere.pdf").exists(), f"{s.out_path.name[:30]}")
    finally:
        server.close(server.DocReq(doc=doc))

    # 12 -----------------------------------------------------------
    theirs = sha(out)
    r = subprocess.run([sys.executable, "-m", "pdf_rewrite.cli", "replace", str(x), "--page", "0",
                        "--run", "0", "--text", "x", "--yes"], cwd=ROOT, capture_output=True, text=True)
    step("12 CLI without --overwrite onto existing file -> exit 3, bytes unchanged, free name given",
         r.returncode == 3 and sha(out) == theirs and "--overwrite" in r.stdout
         and str(engine.next_free(out)) in r.stdout,
         f"exit {r.returncode}: {r.stdout.strip() or r.stderr.strip()[-200:]}")

    # 13 -----------------------------------------------------------
    ok8 = []
    for err in (errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EINVAL, errno.EXDEV):
        def no_link(*_, err=err):
            raise OSError(err, os.strerror(err))
        new = d / f"fresh-{err}.pdf"
        with mock.patch("os.link", no_link):
            try:
                engine.write_file(out, lambda t: shutil.copyfile(x, t))
                refused = False
            except engine.OutputExists:
                refused = True
            engine.write_file(new, lambda t: shutil.copyfile(x, t))
        ok8.append(refused and sha(out) == theirs and new.exists() and sha(new) == sha(x))
    step("13 no hard links (EPERM/ENOTSUP/ENOSYS/EINVAL/EXDEV): refuses existing, creates new", all(ok8),
         str(ok8))

    # 14 -----------------------------------------------------------
    pdoc = pymupdf.open(str(x))
    try:
        engine.save_as_new(pdoc, str(x), out=str(out))
        raised = False
    except engine.OutputExists as ex:
        raised = ex.paths == [str(out)] and ex.suggestion == str(engine.next_free(out))
    finally:
        pdoc.close()
    step("14 save_as_new without overwrite onto existing file -> OutputExists", raised and sha(out) == theirs)

    # 15 -----------------------------------------------------------
    text = engine.list_runs(engine.open_pdf(str(x)), 0)[0].text
    r = subprocess.run([sys.executable, "-m", "pdf_rewrite.cli", "replace", str(x), "--page", "0",
                        "--run", "0", "--text", text, "--yes", "--overwrite"],
                       cwd=ROOT, capture_output=True, text=True)
    step("15 CLI --overwrite onto existing file -> written", written(r) and sha(out) != theirs, f"exit {r.returncode}: {(r.stdout + r.stderr).strip()[-200:]}")

    more(x, d)
    no_split_on_failed_check(x, d)

    leftovers = [f for f in os.listdir(d) if f.startswith(".pdfrw-")]
    step("no temporary files left", not leftovers, ", ".join(leftovers))


def no_split_on_failed_check(x, d):
    doc = server.open_doc(server.OpenReq(path=str(x), fresh=True))["doc_id"]
    n = server.SESSIONS[doc].pages
    try:
        # 24 -----------------------------------------------------------
        text = server.runs(doc, 0)[0]["text"]
        ce, be = status(server.replace, server.ReplaceReq(doc=doc, page=0, run=0, text=text[::-1]))
        main = d / "v.pdf"
        rng = pages.parse_ranges("1-1, 2-", n)
        parts = pages.part_paths(str(main), rng)
        with mock.patch.object(engine, "verify_search", lambda *_a, **_k: ["forced"]):
            c, b = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-", out_name=main.name))
        sp = b.get("split", {}) if c == 200 else {}
        step("24 save check fails -> /split 200, ok false, not split, no parts on disk, main kept",
             ce == 200 and c == 200 and b["ok"] is False and sp.get("done") is False
             and b["parts"] == [] and b.get("stale_parts") == []
             and not any(p.exists() for p in parts) and main.exists(),
             f"{ce} {be if ce != 200 else ''} {c} {sp} {[p.name for p in parts if p.exists()]}"[:300])

        # 25 -----------------------------------------------------------
        c, b = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        counts = []
        for p in (b.get("parts") or [] if c == 200 else []):
            with pymupdf.open(p) as pd:
                counts.append(pd.page_count)
        step("25 check restored -> /split done, part page counts right",
             c == 200 and b.get("split") == {"done": True, "reason": ""} and b.get("ok")
             and b.get("parts") == [str(p) for p in parts] and counts == [1, n - 1],
             f"{c} {b.get('split') if c == 200 else b} ok={b.get('ok') if c == 200 else ''} {counts}"[:300])
        shas = [sha(p) if p.exists() else None for p in parts]

        # 26 -----------------------------------------------------------
        with mock.patch.object(engine, "verify_search", lambda *_a, **_k: ["forced"]):
            c, b = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        sp = b.get("split", {}) if c == 200 else {}
        reason = sp.get("reason", "")
        step("26 save check fails with earlier parts on disk -> listed as stale, left alone",
             c == 200 and sp.get("done") is False and b.get("parts") == []
             and b.get("stale_parts") == [str(p) for p in parts]
             and all(p.name in reason for p in parts)
             and [sha(p) if p.exists() else None for p in parts] == shas,
             f"{c} {sp} {b.get('stale_parts') if c == 200 else b}"[:300])

        # 27 -----------------------------------------------------------
        insert_pdf = pymupdf.Document.insert_pdf
        def drop_last(self, src, *a, from_page=-1, to_page=-1, **k):
            if 0 <= from_page < to_page:
                to_page -= 1
            return insert_pdf(self, src, *a, from_page=from_page, to_page=to_page, **k)
        with mock.patch.object(pymupdf.Document, "insert_pdf", drop_last):
            c, b = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        sp = b.get("split", {}) if c == 200 else {}
        step("27 part with a wrong page count -> not split, nothing written",
             c == 200 and b.get("ok") and sp.get("done") is False and b.get("parts") == []
             and parts[1].name in sp.get("reason", "") and "应为" in sp.get("reason", "")
             and [sha(p) if p.exists() else None for p in parts] == shas,
             f"{c} {sp if c == 200 else b}"[:300])

        # 28 -----------------------------------------------------------
        junk = d / "junk_p1.pdf"
        junk.write_bytes(b"not a pdf\n")
        good = server._check_parts([str(p) for p in parts], rng)
        bad = server._check_parts([str(parts[0]), str(junk)], [(0, 1), (0, 0)])
        junk.unlink()
        step("28 _check_parts: wrong count and unreadable part reported, good parts pass",
             good == [] and len(bad) == 2 and "应为 2 页" in bad[0] and "打不开" in bad[1], str(bad)[:300])
    finally:
        server.close(server.DocReq(doc=doc))


def written(r):
    """The CLI wrote its file. Exit 2 (font list / search VERIFY FAIL, file kept) still
    counts: here we test the write path; a machine without the PDF's own fonts
    substitutes others, and the font check is what page/find_accept are for."""
    return r.returncode in (0, 2) and "written   :" in r.stdout


def cli(*args):
    return subprocess.run([sys.executable, "-m", "pdf_rewrite.cli", *map(str, args)],
                          cwd=ROOT, capture_output=True, text=True)


def more(x, d):
    doc = server.open_doc(server.OpenReq(path=str(x), fresh=True))["doc_id"]
    s = server.SESSIONS[doc]
    replay = s.build
    try:
        # 16 -----------------------------------------------------------
        asked = d / ("冲" * 83 + "a.pdf")                 # 83 * 3 + 5 = 254 bytes
        asked.write_bytes(b"theirs\n")
        c, b = status(server.save, server.SaveReq(doc=doc, out_name=asked.name))
        sug = Path(b["suggestion"]) if c == 409 and b.get("suggestion") else Path("")
        step("16 save-as onto existing 254-byte name -> 409, suggestion from it, fits",
             c == 409 and sug.name.startswith("冲" * 10) and sug.name.endswith("-2.pdf")
             and len(os.fsencode(sug.name)) <= 255 and not engine.exists(sug),
             f"{c} {len(os.fsencode(sug.name))}B {sug.name[-12:]}")

        # 17 -----------------------------------------------------------
        codes = [status(server.save, server.SaveReq(doc=doc, out_name=n))[0]
                 for n in ("a\ud800b.pdf", "a\nb.pdf", "a\x7fb.pdf", "a\tb.pdf")]
        step("17 out_name with lone surrogate / newline / DEL / tab -> 422", codes == [422] * 4, str(codes))

        # 18 -----------------------------------------------------------
        own = d / "own.pdf"
        c0, _ = status(server.save, server.SaveReq(doc=doc, out_name=own.name))   # ours now
        def build_then_touch(target):
            def build():
                with open(target, "ab") as f:
                    f.write(b"\n% their change during the replay\n")
                return replay()
            return build
        s.build = build_then_touch(own)
        try:
            c, b = status(server.save, server.SaveReq(doc=doc))
        finally:
            s.build = replay
        step("18 own file changed during /save replay -> 409, their change kept",
             c0 == 200 and c == 409 and own.read_bytes().endswith(b"% their change during the replay\n"),
             f"{c0} {c} {b if c != 200 else ''}")

        # 19 -----------------------------------------------------------
        c1, b1 = status(server.save, server.SaveReq(doc=doc, overwrite=True))     # own.pdf ours again
        c2, b2 = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))  # parts ours
        part = Path(b2["parts"][1]) if c2 == 200 else d / "missing"
        s.build = build_then_touch(part)
        try:
            c, b = status(server.split, server.SplitReq(doc=doc, ranges="1-1, 2-"))
        finally:
            s.build = replay
        step("19 own split part changed during replay -> 409, kept; saved files reported",
             (c1, c2, c) == (200, 200, 409) and str(part) in b["exists"]
             and part.read_bytes().endswith(b"% their change during the replay\n")
             and b.get("saved", {}).get("path") == str(own),
             f"{c1} {c2} {c} {b if c != 200 else ''}"[:300])
    finally:
        server.close(server.DocReq(doc=doc))

    # 20 ---------------------------------------------------------------
    long_src = d / ("源" * 82 + ".pdf")                    # 250 bytes; *_edited.pdf would be 257
    shutil.copyfile(x, long_src)
    before = sorted(os.listdir(d))
    r = cli("replace", long_src, "--page", 0, "--run", 0, "--text", "x", "--yes")
    step("20 CLI, output name > 255 bytes -> clean error, nothing written",
         r.returncode not in (0, 3) and "Traceback" not in r.stderr and "too long" in r.stderr
         and sorted(os.listdir(d)) == before, f"exit {r.returncode}: {r.stderr.strip()[-160:]}")
    long_src.unlink()

    # 21 ---------------------------------------------------------------
    src255 = d / ("界" * 81 + "a.pdf")                     # 248 bytes; *_edited.pdf is 255
    shutil.copyfile(x, src255)
    out255 = engine.output_path(str(src255))
    out255.write_bytes(b"theirs\n")
    r = cli("replace", src255, "--page", 0, "--run", 0, "--text", "x", "--yes")
    sug = [w.rstrip(",.") for w in r.stdout.split() if w.rstrip(",.").endswith("-2.pdf")]
    step("21 CLI, existing 255-byte output -> exit 3, suggestion fits",
         r.returncode == 3 and "Traceback" not in r.stderr and out255.read_bytes() == b"theirs\n"
         and bool(sug) and len(os.fsencode(Path(sug[0]).name)) <= 255,
         f"exit {r.returncode}: {(r.stdout + r.stderr).strip()[-160:]}")
    src255.unlink(); out255.unlink()

    # 22 ---------------------------------------------------------------
    src240 = d / ("s" * 236 + ".pdf")
    shutil.copyfile(x, src240)
    text = engine.list_runs(engine.open_pdf(str(x)), 0)[0].text
    r = cli("replace", src240, "--page", 0, "--run", 0, "--text", text, "--yes")
    out240 = engine.output_path(str(src240))
    step("22 CLI on a 240-byte PDF name -> written", written(r) and out240.exists(),
         f"exit {r.returncode}: {(r.stdout + r.stderr).strip()[-160:]}")
    src240.unlink(); out240.unlink(missing_ok=True)

    # 23 ---------------------------------------------------------------
    old, fresh, other = d / ".pdfrw-deadbeef.tmp", d / ".pdfrw-cafebabe.tmp", d / ".pdfrw-notours.tmp"
    for f in (old, fresh, other):
        f.write_bytes(b"leftover")
    two_hours_ago = time.time() - 7200
    for f in (old, other):
        os.utime(f, (two_hours_ago, two_hours_ago))
    tc, lines, quiet = unittest.TestCase(), [], False
    try:
        with tc.assertLogs("pdf_rewrite.engine", "INFO") as cm:
            engine.write_file(d / "sweep.pdf", lambda t: shutil.copyfile(x, t))
        lines = [r.getMessage() for r in cm.records]
    except AssertionError:                       # nothing logged: reported below as FAIL
        pass
    try:
        with tc.assertNoLogs("pdf_rewrite.engine", "INFO"):
            engine.write_file(d / "sweep2.pdf", lambda t: shutil.copyfile(x, t))   # nothing left: no line
        quiet = True
    except AssertionError:
        pass
    step("23 old .pdfrw-*.tmp swept, fresh and other files kept; one log line",
         not old.exists() and fresh.exists() and other.exists() and quiet
         and lines == ["swept 1 stale temp file(s): .pdfrw-deadbeef.tmp"], f"{lines} quiet={quiet}")
    fresh.unlink(); other.unlink()


if __name__ == "__main__":
    os.chdir(ROOT)
    main()
