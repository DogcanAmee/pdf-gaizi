"""Acceptance tests driven through the web UI in a real browser.

Needs Playwright, which is NOT in requirements.txt:

    pip install playwright && playwright install chromium

    python tests/ui_accept.py                 # starts its own server on 127.0.0.1:7790
    python tests/ui_accept.py --channel chrome   # use the installed Google Chrome instead
    python tests/ui_accept.py --url http://127.0.0.1:7788   # an already running server

Works on a copy of samples/test.pdf in a temporary directory, or, without that
file, on a synthetic one of the same shape (synth.order_book); the first line
printed says which. The written files go there too, and the directory is deleted
at the end. Nothing in samples/ is written or deleted.
The page has no path box: files are opened with the page's own openOther(), as
「最近打开」 does.

Steps, in the order they run:
  1. page index 2: "素食鸡" -> "牛肉丸", preview, write -> compare ok, changed [2]
  2. page index 4: title date -> "2026-10-10", write -> compare ok, expected [2, 4]
  3. the "素食鸡" cell again: a 10-character text (~110pt; the cell leaves 100.3pt)
     -> width bar red, preview and write disabled
  4. close the tab, open a new one -> same document, edits still there
  5. another program puts a file at test_edited.pdf -> a new change, 「保存全部修改」
     (grey while there is nothing to save) shows the "already exists" dialog -> 另存为 -> test_edited-2.pdf, compare ok, the
     other file's bytes unchanged
  6. a new unsaved change hides 「已保存」; opening another file clears the find boxes
  7. that change dropped again (another page): 「已保存」 is back
  8. the only edit of a file written, then undone: 「已保存」 goes, writing is possible
     again, and the file written then has the original text
  9. a write that failed: the file is as it was, nothing says 已保存, writing is still
     possible; the change put back to what the file has: 「已保存」 is back
 10. another program replaced the written file: turning the page takes 「已保存」 away and
     lights 「保存全部修改」; the overwrite is cancelled: it stays away after paging, a
     dropped preview and an undo, until written again
 11. the written file replaced, or deleted, and only the page turned: 「已保存」 goes and
     writing is possible; with the file as it was it stays, without a flicker
 12. the file replaced while the save was answering: no 「已保存」, asked to save again
 13. two actions overlap (answers held back, so every time), either one ending last, one of
     them failing, one starting another: all buttons locked until the last has ended, then
     as they were
 14. a tab, another cell, typing or a thumbnail used, with the real mouse and keyboard, while
     a write is under way (its page image or its save held back): nothing happens, the new
     text is in the file when 「已保存」 shows, and the same click works again afterwards; a
     write that fails is not undone by them; 「保存全部修改」 includes the preview on screen
 15. page turns: only the newest answer decides about 「已保存」, a replaced page is not asked for
 16. text changed after its preview, 「保存全部修改」 before the automatic check: the new text is
     saved with the rest; if it does not fit nothing is saved, the text stays, a message says
     why; the same with an edit written elsewhere
 17. the same when that check has long ended, and for text that was never previewed
 18. no JavaScript errors on either tab
 19. the server listens on 127.0.0.1 only (lsof)
Every write is re-checked with tests/compare_pages.py --expect and a text search
in the written file. Exit 1 on any failure.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import synth  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "samples/test.pdf"
SRC = OUT = OUT2 = None                # the copy and its outputs, set in main()
TOO_WIDE = "素食鸡块和天花板蓝莓"     # 10 CJK ~110pt; the width check measures to the cell's rule, 100.3pt
PY = str(ROOT / ".venv/bin/python") if (ROOT / ".venv/bin/python").exists() else sys.executable
results = []
# Every button that must stay locked while an action runs.
LOCKED = ["previewBtn", "writeBtn", "undoBtn", "homeBtn", "freshBtn", "pickBtn", "prev", "next", "saveBtn", "addBtn",
          "sigBtn", "formBtn", "itemDel", "rotL", "rotR", "pgUp", "pgDown", "pgDel", "insBlank", "insPdf", "mergePdf",
          "splitBtn", "splitEach", "findBtn", "findAll", "findNone", "findApply"]


def step(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def open_file(pg, path):
    pg.evaluate("p => openOther({ path: p })", str(path))


def says_ok(res, pages):
    """The page's own report: saved, and every check passed for just these pages (from 1)."""
    return (res.startswith("已保存：") and "没通过" not in res and "字体：没改的字字体没有变化" in res and "处都能搜到" in res
            and "个都还在原来的位置" in res and f"有变化的页：第 {pages} 页，和改过的页一致" in res)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def compare_pages(expect_pages, out=None):
    r = subprocess.run([PY, "tests/compare_pages.py", str(SRC), str(out or OUT), "--expect", expect_pages],
                       cwd=ROOT, capture_output=True, text=True)
    return r.returncode == 0, r.stdout.strip().splitlines()[-1]


def searchable(page, text):
    code = f"import pymupdf; print(len(pymupdf.open({str(OUT)!r})[{page}].search_for({text!r})))"
    r = subprocess.run([PY, "-c", code], cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip() not in ("", "0")


def page_text(path, page):
    code = f"import pymupdf; print(pymupdf.open({str(path)!r})[{page}].get_text())"
    return subprocess.run([PY, "-c", code], cwd=ROOT, capture_output=True, text=True).stdout


def start_server(port):
    code = ("import uvicorn; from pdf_rewrite.server import app; "
            f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')")
    proc = subprocess.Popen([PY, "-c", code], cwd=ROOT)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.5)
            return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    sys.exit(f"server on port {port} did not start")


def page_to(pg, index):
    for _ in range(40):
        label = pg.locator("#pageLabel").inner_text()
        current = int(label.split()[1]) - 1              # "第 3 / 19 页"
        if current == index:
            return
        pg.click("#next" if current < index else "#prev")
        expect(pg.locator("#pageLabel")).not_to_have_text(label)


def write(pg, run_selector, text):
    pg.locator(run_selector).first.click()
    pg.fill("#newtext", text)
    expect(pg.locator("#writeBtn")).to_be_enabled()
    pg.click("#writeBtn")
    expect(pg.locator("#result")).to_be_visible()
    return pg.locator("#result").text_content()          # 核对明细 is folded away


def usable(pg):
    """The buttons that can be clicked now."""
    return pg.evaluate("ids => ids.filter(i => !document.getElementById(i).disabled)", LOCKED)


class Held:
    """Keep the answers to `pattern` back until told, so that actions overlap for certain."""
    def __init__(self, pg, pattern):
        self.pg, self.pattern, self.routes, self.open = pg, pattern, [], False
        pg.route(pattern, lambda r: r.continue_() if self.open else self.routes.append(r))

    def arrived(self):
        for _ in range(150):
            if self.routes:
                return
            self.pg.wait_for_timeout(100)
        raise AssertionError(f"no request to {self.pattern}")

    def answer(self, **kw):                 # without arguments: the server's own answer
        self.open = True
        with self.pg.expect_response(self.pattern):
            for r in self.routes:
                r.fulfill(**kw) if kw else r.continue_()
        self.pg.unroute(self.pattern)
        self.pg.wait_for_timeout(100)       # the page's own code after the answer


def overlaps(pg):
    """[(case, buttons usable too early, buttons wrong at the end)], empty lists when right."""
    out = []
    idle = usable(pg)
    grey = [b for b in ("homeBtn", "freshBtn", "pickBtn") if b not in idle]
    if grey:                                # an earlier step's own overlap already did it
        return [("before the test", [], grey)]
    failed = dict(status=500, json={"detail": "没有选成"})

    def case(name, early, want=idle):
        for _ in range(50):                 # a slow machine may need a moment; locked for good stays wrong
            wrong = sorted(set(want) ^ set(usable(pg)))
            if not wrong:
                break
            pg.wait_for_timeout(100)
        out.append((name, early, wrong))
        return not wrong                    # else stop: the next click would only time out

    for name, typing_last in (("typing ends last", True), ("failed click ends last", False)):
        pick, check = Held(pg, "**/pick"), Held(pg, "**/check")
        pg.click("#pickBtn")
        pick.arrived()
        pg.fill("#newtext", "牛肉" if typing_last else "牛丸")      # its check starts after the click
        check.arrived()
        early = usable(pg)
        pick.answer(**failed) if typing_last else check.answer()
        early += usable(pg)
        check.answer() if typing_last else pick.answer(**failed)
        if not case(name, early):
            return out

    # An action that starts another one and ends first; the inner one fails.
    pg.evaluate("""() => { guard(async () => { guard(() => new Promise((_, no) => window.failInner = no))(); })(); }""")
    pg.wait_for_timeout(100)
    early = usable(pg)
    pg.evaluate("failInner(new Error('inner'))")
    if not case("inner action fails last", early):
        return out
    # ... and one that waits for the inner one: must not lock up.
    pg.evaluate("() => guard(() => guard(async () => { throw new Error('inner'); })())()")
    if not case("inner action awaited", []):
        return out

    # A page turn sets some buttons itself before the page is there.
    runs = Held(pg, "**/runs/**")
    pg.click("#next")
    runs.arrived()
    early = usable(pg)
    runs.answer()
    unselected = [b for b in idle if b not in ("previewBtn", "writeBtn", "saveBtn")]     # nothing typed any more
    if not case("page turn", early, unselected):
        return out

    # Two pages double-clicked in a row: the second image replaces the first while it still loads.
    pg.click("#tabs button[data-mode=pages]")
    expect(pg.locator("#pgDel")).to_be_enabled()
    image = Held(pg, "**/page/**")
    pg.locator(".thumb").nth(1).dispatch_event("dblclick")   # the thumbnails still move while they load
    image.arrived()
    pg.locator(".thumb").nth(2).dispatch_event("dblclick")
    pg.wait_for_timeout(200)
    early = usable(pg)
    image.answer()
    case("second page while the first loads", early, unselected)
    return out


def asked(pg, part, clear=False):
    """The page's own requests with `part` in the URL. Noted inside the page: Playwright's request
    events can miss the ones sent just as a Held pattern is taken off."""
    return pg.evaluate("""([part, clear]) => {
        if (!window.asked) {
            window.asked = []; const real = window.fetch;
            window.fetch = (u, ...a) => { window.asked.push(String(u)); return real(u, ...a); };
        }
        if (clear) window.asked.length = 0;
        return window.asked.filter(u => u.includes(part)); }""", [part, clear])


def writes(pg, src, out):
    """[(case, what is wrong)]: other actions while a write is under way."""
    bad, original = [], sha(src)
    result, new, cell = pg.locator("#result"), pg.locator("#newtext"), '.run[title="素食鸡 "]'
    pages_tab, replace_tab = "#tabs button[data-mode=pages]", "#tabs button[data-mode=replace]"

    def fresh():                            # the original again, nothing written yet
        out.unlink(missing_ok=True)
        pg.once("dialog", lambda d: d.accept())
        pg.click("#freshBtn")
        expect(pg.locator("#msg")).to_contain_text("已从原件重新开始")
        expect(pg.locator("#next")).to_be_enabled()
        pg.click(replace_tab)
        page_to(pg, 2)
        pg.locator(cell).click()
        new.fill("牛肉丸")
        expect(pg.locator("#writeBtn")).to_be_enabled()
        asked(pg, "/undo", clear=True)

    def case(name, **checks):
        bad.extend((name, k) for k, ok in checks.items() if not ok)

    def saved():                            # looked at the moment the green notice is there
        try:
            expect(result).to_be_visible()
        except AssertionError:
            return dict(green=False)
        return dict(green=result.get_attribute("class") == "ok", in_file="牛肉丸" in page_text(out, 2),
                    not_undone=not asked(pg, "/undo"), original=sha(src) == original)

    def unlocked():
        try:
            expect(pg.locator("#homeBtn")).to_be_enabled()
            return not pg.evaluate("document.querySelector('main').inert")
        except AssertionError:
            return False

    def shown(selector):
        try:
            expect(pg.locator(selector)).to_be_visible()
            return True
        except AssertionError:
            return False

    def place(target):
        # Scrolled there and standing still: the thumbnails move while they load.
        target.scroll_into_view_if_needed()
        was = None
        while (b := target.bounding_box()) != was:
            was = b
            pg.wait_for_timeout(150)
        return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

    # The mouse itself, at a place: locator.click() would wait for the lock to go.
    def click(at):
        pg.mouse.click(*at)
        pg.wait_for_timeout(300)

    # The page image of the write held back, then a tab.
    fresh()
    at = place(pg.locator(pages_tab))
    image = Held(pg, "**/page/**")
    pg.click("#writeBtn")
    image.arrived()
    click(at)
    refused = pg.locator("#pane-pages").is_hidden()
    image.answer()
    case("tab, page image held", refused=refused, **saved(), unlocked=unlocked(),
         not_later=pg.locator("#pane-pages").is_hidden())
    click(at)
    case("the same tab afterwards", works=shown("#pane-pages"), unlocked=unlocked())

    # The save itself held back, then another cell.
    fresh()
    save = Held(pg, "**/save")
    pg.click("#writeBtn")
    save.arrived()
    other = pg.locator(".run:not(.edited)").first
    title, at = other.get_attribute("title"), place(other)
    click(at)
    refused = pg.locator("#orig").text_content() != title
    save.answer()
    case("another cell, save held", refused=refused, **saved(), unlocked=unlocked(),
         not_later=pg.locator("#orig").text_content() != title)
    click(at)
    case("the same cell afterwards", works=pg.locator("#orig").text_content() == title and new.is_enabled(),
         unlocked=unlocked())

    # ... and typing: the box is closed until the write has ended.
    fresh()
    save = Held(pg, "**/save")
    pg.click("#writeBtn")
    save.arrived()
    pg.mouse.click(*place(new))
    pg.keyboard.type("9")
    closed = new.input_value() == "牛肉丸"
    pg.evaluate("""() => { const n = document.getElementById('newtext');
        n.value = '牛'; n.dispatchEvent(new Event('input')); }""")          # typed just before the click
    pg.wait_for_timeout(500)
    save.answer()
    case("typing, save held", closed=closed, **saved(), unlocked=unlocked())

    # 「保存全部修改」 with a preview on screen, then a thumbnail double-clicked meanwhile.
    fresh()
    pg.click("#previewBtn")
    expect(pg.locator("#previews")).to_be_visible()
    expect(pg.locator("#saveBtn")).to_be_enabled()
    at = place(pg.locator(pages_tab))
    save = Held(pg, "**/save")
    pg.click("#saveBtn")
    save.arrived()
    click(at)
    refused = pg.locator("#pane-pages").is_hidden()
    save.answer()
    case("save all with a preview, then a tab", refused=refused, **saved(), unlocked=unlocked(),
         not_later=pg.locator("#pane-pages").is_hidden())

    # Written, then saved again from the page list, and a thumbnail double-clicked meanwhile.
    fresh()
    pg.click("#writeBtn")
    expect(result).to_be_visible()
    out.unlink()                            # 「保存全部修改」 is grey while the saved file is there
    pg.click(pages_tab)
    expect(pg.locator(".thumb").nth(4)).to_be_visible()
    expect(pg.locator("#saveBtn")).to_be_enabled()
    asked(pg, "/undo", clear=True)
    thumb = pg.locator(".thumb").nth(4)
    save = Held(pg, "**/save")
    pg.locator("#saveBtn").dispatch_event("click")      # no scrolling: the thumbnail stays where it is
    save.arrived()
    at = place(thumb)
    pg.mouse.dblclick(*at)
    pg.wait_for_timeout(300)
    refused = "第 3 " in pg.locator("#pageLabel").inner_text()
    save.answer()
    case("thumbnail, save held", refused=refused, **saved(), unlocked=unlocked(),
         not_later="第 3 " in pg.locator("#pageLabel").inner_text())
    pg.mouse.dblclick(*place(thumb))
    try:
        expect(pg.locator("#pageLabel")).to_contain_text("第 5 ")
        works = True
    except AssertionError:
        works = False
    case("the same thumbnail afterwards", works=works, unlocked=unlocked())

    # The write fails: the click meanwhile must neither undo the edit nor take the message away.
    fresh()
    at = place(pg.locator(pages_tab))
    save = Held(pg, "**/save")
    pg.click("#writeBtn")
    save.arrived()
    click(at)
    save.answer(status=500, json={"detail": "没有写成"})
    case("tab, write fails", unlocked=unlocked(), message="没有写成" in pg.locator("#msg").inner_text(),
         no_green=result.is_hidden(), no_file=not out.exists(), not_undone=not asked(pg, "/undo"),
         text_kept=new.input_value() == "牛肉丸" and new.is_enabled())
    if pg.locator("#writeBtn").is_enabled():
        pg.click("#writeBtn")
        case("written again after that", **saved(), unlocked=unlocked())
    else:
        case("written again after that", can_write=False)

    # Someone else's file is there: the overwrite is cancelled, the edit can still be saved.
    fresh()
    shutil.copyfile(src, out)
    at = place(pg.locator(pages_tab))
    save = Held(pg, "**/save")
    pg.click("#writeBtn")
    save.arrived()
    click(at)
    refused = pg.locator("#pane-pages").is_hidden()
    save.answer()
    expect(pg.locator("#existsDlg")).to_be_visible()
    pg.click("#existsCancel")
    case("overwrite cancelled", refused=refused, unlocked=unlocked(), not_later=pg.locator("#pane-pages").is_hidden(), no_green=result.is_hidden(),
         file_untouched=sha(out) == original, can_save=pg.locator("#saveBtn").is_enabled())
    if pg.locator("#saveBtn").is_enabled():
        pg.click("#saveBtn")
        expect(pg.locator("#existsDlg")).to_be_visible()
        pg.click("#existsOverwrite")
        case("saved after cancelling", **saved(), unlocked=unlocked())
    return bad


def typed_then_saved(pg, src, out, ways):
    """[(case, what is wrong)]: 「保存全部修改」 with text in the box that was not written yet.
    ways: (previewed something else first, ms between typing and the click)."""
    bad, original = [], sha(src)
    result, new, msg = pg.locator("#result"), pg.locator("#newtext"), pg.locator("#msg")

    def on_disk(text):                      # the cell holds `text` and nothing else of ours
        now = page_text(out, 2)
        return text in now and not any(t in now for t in ("素食鸡", "牛肉丸") if t not in text)

    for previewed, wait, elsewhere, typed in [(p, w, e, t) for p, w in ways for e in (False, True)
                                              for t in ("牛肉", TOO_WIDE)]:
        name = (f"{typed}, {'after a preview' if previewed else 'no preview'}, {wait} ms"
                + (", another edit written" if elsewhere else ""))
        out.unlink(missing_ok=True)
        pg.once("dialog", lambda d: d.accept())
        pg.click("#freshBtn")
        expect(msg).to_contain_text("已从原件重新开始")
        expect(pg.locator("#next")).to_be_enabled()
        pg.click("#tabs button[data-mode=replace]")
        date = ""
        if elsewhere:
            page_to(pg, 4)
            date = pg.locator(".run").first.get_attribute("title").strip()[:-2] + "10"
            write(pg, ".run >> nth=0", date)
        before = sha(out) if elsewhere else None
        page_to(pg, 2)
        pg.locator('.run[title="素食鸡 "]').click()
        if previewed:
            new.fill("牛肉丸")
            expect(pg.locator("#previewBtn")).to_be_enabled()
            pg.click("#previewBtn")
            expect(pg.locator("#previews")).to_be_visible()
            expect(pg.locator("#saveBtn")).to_be_enabled()
        asked(pg, "/save", clear=True)
        # With 0 ms typed and clicked in one go: before the check that typing starts, on any machine.
        # green: how often the notice changed while it was visible, not only how it ended.
        pg.evaluate("""async ([text, wait]) => {
            window.green = 0;
            window.watch = new MutationObserver(() => { if (!$("result").hidden) window.green++; });
            window.watch.observe($("result"), { attributes: true });
            $("newtext").value = text; $("newtext").dispatchEvent(new Event("input"));
            if (wait) await new Promise(res => setTimeout(res, wait));
            window.couldClick = !$("saveBtn").disabled;
            $("saveBtn").click(); }""", [typed, wait])
        pg.wait_for_timeout(800)            # longer than that check takes to start and end
        expect(pg.locator("#homeBtn")).to_be_enabled()
        green = pg.evaluate("() => { window.watch.disconnect(); return window.green; }")
        wrong = dict(clickable=pg.evaluate("window.couldClick"), original=sha(src) == original)
        if typed == TOO_WIDE:
            wrong.update(text_kept=new.input_value() == typed and new.is_enabled(),
                         cell_kept=pg.locator(".run.selected").count() == 1
                         and pg.locator("#orig").text_content() == "素食鸡 ",
                         message="写不进去" in msg.inner_text() and "放不下" in msg.inner_text(),
                         no_green=not green and result.is_hidden(), not_saved=not asked(pg, "/save"),
                         file=(sha(out) if out.exists() else None) == before,
                         write_button=pg.locator("#writeBtn").is_disabled(),
                         can_save=pg.locator("#saveBtn").is_enabled())
        else:
            wrong.update(green=result.is_visible() and result.get_attribute("class") == "ok",
                         saved_once=len(asked(pg, "/save")) == 1, file=out.exists() and on_disk("牛肉"),
                         elsewhere=not elsewhere or date in page_text(out, 4),
                         box_closed=new.is_disabled() and not new.input_value(), nothing_left=pg.locator("#saveBtn").is_disabled())
        bad.extend((name, k) for k, ok in wrong.items() if not ok)
        if typed != TOO_WIDE or not all(wrong.values()):
            continue                        # the rest would only time out
        new.fill("牛肉")                     # shorter: now it can be written
        expect(pg.locator("#writeBtn")).to_be_enabled()
        pg.click("#writeBtn")
        expect(new).to_be_disabled()
        expect(pg.locator("#homeBtn")).to_be_enabled()
        if not (result.get_attribute("class") == "ok" and result.is_visible() and on_disk("牛肉")
                and (not elsewhere or date in page_text(out, 4)) and sha(src) == original):
            bad.append((name, "written afterwards"))
    return bad


def turns(pg, out):
    """[(case, what is wrong)]: answers that come back after newer ones."""
    bad, result = [], pg.locator("#result")
    good = out.read_bytes()
    held = []
    pg.route("**/unsaved/*", lambda r: held.append(r))

    def arrived(n):
        for _ in range(150):
            if len(held) >= n:
                return
            pg.wait_for_timeout(100)
        raise AssertionError(f"{len(held)} of {n} requests to /unsaved")

    # The first answer is taken while the file is good and delivered last, after "changed".
    pg.evaluate("() => { recheckSaved(); }")
    arrived(1)
    first = held[0].fetch()
    out.write_bytes(good + b" ")
    pg.evaluate("() => { recheckSaved(); }")
    arrived(2)
    held[1].continue_()
    expect(result).to_be_hidden()
    held[0].fulfill(response=first)
    pg.wait_for_timeout(300)
    if result.is_visible():
        bad.append(("late answer", "已保存 is back over a changed file"))
    pg.unroute("**/unsaved/*")
    out.write_bytes(good)

    # A refresh replaced while its image loads: its page's runs are not asked for.
    pg.click("#tabs button[data-mode=pages]")
    expect(pg.locator(".thumb").nth(6)).to_be_visible()
    expect(pg.locator("#homeBtn")).to_be_enabled()
    asked(pg, "/runs/", clear=True)
    image = Held(pg, "**/page/**")
    pg.locator(".thumb").nth(5).dispatch_event("dblclick")
    image.arrived()
    pg.locator(".thumb").nth(6).dispatch_event("dblclick")
    pg.wait_for_timeout(300)
    image.answer()
    expect(pg.locator("#homeBtn")).to_be_enabled()
    runs = [u.rsplit("/", 1)[1] for u in asked(pg, "/runs/")]
    if runs != ["6"]:
        bad.append(("replaced page", f"runs asked for: {runs}"))
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="use this running server instead of starting one")
    ap.add_argument("--port", type=int, default=7790)
    ap.add_argument("--channel", help='browser channel, e.g. "chrome"')
    ap.add_argument("--headed", action="store_true")
    a = ap.parse_args()
    expect.set_options(timeout=15000)
    global SRC, OUT, OUT2
    with tempfile.TemporaryDirectory() as tmp:       # temporary input and output files, deleted on exit
        d = Path(tmp).resolve()                      # /var -> /private/var on macOS
        SRC, OUT, OUT2 = d / "test.pdf", d / "test_edited.pdf", d / "test_edited-2.pdf"
        if SAMPLE.exists():
            shutil.copyfile(SAMPLE, SRC)
        else:
            synth.order_book(SRC, TOO_WIDE + "牛肉丸")
        print(f"file: {'copy of samples/test.pdf' if SAMPLE.exists() else 'synthetic (no samples/test.pdf)'}")
        run(a)
    print(f"{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


def run(a):

    server = None if a.url else start_server(a.port)
    url = a.url or f"http://127.0.0.1:{a.port}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel=a.channel, headless=not a.headed)
            ctx = browser.new_context(viewport={"width": 1400, "height": 1000})
            pg = ctx.new_page()
            errors = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.goto(url)
            pg.wait_for_function("window.PDFApp")
            open_file(pg, SRC)
            expect(pg.locator("#docinfo")).to_contain_text("19 页")

            # 1 -----------------------------------------------------------
            page_to(pg, 2)
            pg.locator('.run[title="素食鸡 "]').click()
            pg.fill("#newtext", "牛肉丸")
            expect(pg.locator("#previewBtn")).to_be_enabled()
            pg.click("#previewBtn")
            expect(pg.locator("#previews")).to_be_visible()
            pg.click("#writeBtn")
            expect(pg.locator("#result")).to_be_visible()
            res = pg.locator("#result").text_content()
            ok, line = compare_pages("2")
            step("1 page 2 素食鸡 -> 牛肉丸",
                 says_ok(res, "3") and ok and searchable(2, "牛肉丸"), line)

            # 2 -----------------------------------------------------------
            page_to(pg, 4)
            title = pg.locator(".run").first.get_attribute("title").strip()   # "<place> - 2026-10-09"
            res = write(pg, ".run >> nth=0", title[:-2] + "10")
            ok, line = compare_pages("2,4")
            step("2 page 4 date, expected [2, 4]",
                 says_ok(res, "3、5") and ok and searchable(4, "2026-10-10"), line)

            # 3 -----------------------------------------------------------
            page_to(pg, 2)
            pg.locator(".run.edited").first.click()          # the former 素食鸡 cell
            pg.fill("#newtext", TOO_WIDE)
            expect(pg.locator("#barlabel")).to_contain_text("太宽")
            step(f"3 {TOO_WIDE} blocked",
                 "bad" in (pg.locator("#bar").get_attribute("class") or "")
                 and pg.locator("#writeBtn").is_disabled() and pg.locator("#previewBtn").is_disabled(),
                 pg.locator("#barlabel").inner_text())

            # 4 -----------------------------------------------------------
            pg.close()
            pg2 = ctx.new_page()
            pg2.on("pageerror", lambda e: errors.append(str(e)))
            pg2.goto(url)
            expect(pg2.locator("#edits")).to_contain_text("2 处")
            step("4 tab reopened, edits kept", pg2.locator(".run.edited").count() >= 1,
                 pg2.locator("#edits").inner_text())

            # 5 -----------------------------------------------------------
            shutil.copyfile(SRC, OUT)                    # someone else's file at the output name
            theirs = sha(OUT)
            grey = pg2.locator("#saveBtn").is_disabled()          # all of it is in the saved file
            page_to(pg2, 4)
            pg2.locator(".run.edited").first.click()
            pg2.fill("#newtext", title[:-2] + "11")
            expect(pg2.locator("#previewBtn")).to_be_enabled()
            pg2.click("#previewBtn")
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            pg2.click("#saveBtn")
            expect(pg2.locator("#existsDlg")).to_be_visible()
            listed = pg2.locator("#existsList").inner_text()
            expect(pg2.locator("#existsSaveAs")).to_contain_text("test_edited-2.pdf")
            pg2.click("#existsSaveAs")
            expect(pg2.locator("#result")).to_be_visible()
            res = pg2.locator("#result").text_content()
            ok, line = compare_pages("2,4", OUT2)
            step("5 existing file: dialog -> 另存为 test_edited-2.pdf, old file unchanged",
                 grey and "test_edited.pdf" in listed and "test_edited-2.pdf" in res and says_ok(res, "3、5")
                 and "2026-10-11" in page_text(OUT2, 4) and ok and sha(OUT) == theirs, line)
            page_to(pg2, 2)

            # 6 -----------------------------------------------------------
            pg2.locator(".run.edited").first.click()
            pg2.fill("#newtext", "牛肉")
            expect(pg2.locator("#previewBtn")).to_be_enabled()
            pg2.click("#previewBtn")
            expect(pg2.locator("#previews")).to_be_visible()
            unsaved_hidden = pg2.locator("#result").is_hidden()
            pg2.click("#next")
            expect(pg2.locator("#pageLabel")).to_contain_text("第 4")
            pg2.click("#prev")
            expect(pg2.locator("#pageLabel")).to_contain_text("第 3")
            expect(pg2.locator(".run.edited").first).to_be_visible()
            back = pg2.locator("#result").is_visible()
            pg2.click("#tabs button[data-mode=find]")
            pg2.fill("#findQ", "牛肉丸")
            pg2.click("#findBtn")
            expect(pg2.locator(".hit")).to_have_count(1)
            other = SRC.with_name("other.pdf")
            shutil.copyfile(SRC, other)
            open_file(pg2, other)
            expect(pg2.locator("#docinfo")).to_contain_text("other.pdf")
            left = pg2.locator(".hit").count()
            step("6 已保存 goes away on a new change, find boxes on another file", unsaved_hidden and left == 0,
                 f"hidden={unsaved_hidden}, boxes left={left}")
            step("7 已保存 comes back when the change is dropped", back)

            # 8 -----------------------------------------------------------
            pg2.click("#tabs button[data-mode=replace]")
            page_to(pg2, 2)
            write(pg2, '.run[title="素食鸡 "]', "牛肉丸")
            out = other.with_stem("other_edited")
            wrote = "牛肉丸" in page_text(out, 2)
            pg2.click("#undoBtn")
            expect(pg2.locator('.run[title="素食鸡 "]')).to_be_visible()
            gone = pg2.locator("#result").is_hidden()
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            pg2.click("#saveBtn")
            expect(pg2.locator("#result")).to_be_visible()
            now = page_text(out, 2)
            step("8 saved edit undone: can be written again", wrote and gone and "素食鸡" in now and "牛肉丸" not in now,
                 f"written={wrote}, notice gone={gone}")

            # 9 -----------------------------------------------------------
            result = pg2.locator("#result")
            write(pg2, '.run[title="素食鸡 "]', "牛肉丸")
            before = sha(out)
            pg2.click("#undoBtn")                        # 「保存全部修改」 is grey until something changed
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            pg2.route("**/save", lambda r: r.fulfill(status=500, json={"detail": "没有写成"}))
            pg2.click("#saveBtn")
            expect(pg2.locator("#msg")).to_contain_text("没有写成")
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            quiet = result.is_hidden()
            pg2.unroute("**/save")
            kept = sha(out) == before
            pg2.locator('.run[title="素食鸡 "]').first.click()
            pg2.fill("#newtext", "牛肉丸")
            expect(pg2.locator("#previewBtn")).to_be_enabled()
            pg2.click("#previewBtn")
            expect(result).to_be_visible()               # the same as the file again
            step("9 write failed: file as it was, not shown as saved; 已保存 back with the same content",
                 quiet and kept and sha(out) == before, f"hidden={quiet}, file kept={kept}")
            with pg2.expect_response("**/save"):
                pg2.click("#writeBtn")
            expect(result).to_be_visible()
            expect(pg2.locator("#saveBtn")).to_be_disabled()

            # 10 ----------------------------------------------------------
            shutil.copyfile(SRC, out)
            page_to(pg2, 3)
            page_to(pg2, 2)
            expect(result).to_be_hidden()
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            pg2.click("#saveBtn")
            expect(pg2.locator("#existsDlg")).to_be_visible()
            pg2.click("#existsCancel")
            expect(pg2.locator("#msg")).to_contain_text("已取消")
            pg2.wait_for_load_state("networkidle")
            hidden = [result.is_hidden()]
            page_to(pg2, 3)
            page_to(pg2, 2)
            hidden.append(result.is_hidden())
            pg2.locator(".run.edited").first.click()
            pg2.fill("#newtext", "牛肉")
            expect(pg2.locator("#previewBtn")).to_be_enabled()
            pg2.click("#previewBtn")
            expect(pg2.locator("#previews")).to_be_visible()
            page_to(pg2, 3)
            page_to(pg2, 2)
            expect(pg2.locator(".run.edited").first).to_be_visible()
            hidden.append(result.is_hidden())
            pg2.click("#undoBtn")
            expect(pg2.locator('.run[title="素食鸡 "]')).to_be_visible()
            hidden.append(result.is_hidden())
            theirs = "素食鸡" in page_text(out, 2)
            pg2.locator('.run[title="素食鸡 "]').first.click()
            pg2.fill("#newtext", "牛肉丸")
            expect(pg2.locator("#writeBtn")).to_be_enabled()
            pg2.click("#writeBtn")
            expect(pg2.locator("#existsDlg")).to_be_visible()
            pg2.click("#existsOverwrite")
            expect(result).to_be_visible()
            step("10 file replaced, overwrite cancelled: 已保存 gone until written again",
                 all(hidden) and theirs and "牛肉丸" in page_text(out, 2), f"hidden={hidden}")

            # 11 ----------------------------------------------------------
            seen = []
            for harm in (lambda: shutil.copyfile(SRC, out), out.unlink):
                good = out.read_bytes()
                pg2.evaluate("""() => { window.flicker = 0; new MutationObserver(() => window.flicker++)
                    .observe(document.getElementById('result'), { attributes: true, childList: true }); }""")
                for i in (3, 2):
                    with pg2.expect_response("**/unsaved/*"):
                        page_to(pg2, i)
                kept = result.is_visible() and "已保存：" in result.inner_text()
                still = pg2.evaluate("""() => new Promise(r => setTimeout(() => r(window.flicker), 50))""")
                harm()
                page_to(pg2, 3)
                expect(result).to_be_hidden()
                expect(pg2.locator("#saveBtn")).to_be_enabled()
                seen.append((kept, still, good != (out.read_bytes() if out.exists() else b"")))
                pg2.click("#saveBtn")
                if out.exists():
                    expect(pg2.locator("#existsDlg")).to_be_visible()
                    pg2.click("#existsOverwrite")
                expect(result).to_contain_text("已保存：")
                page_to(pg2, 2)
            step("11 file replaced or deleted, page turned: 已保存 gone; untouched: it stays, no flicker",
                 all(k and not n and c for k, n, c in seen) and "牛肉丸" in page_text(out, 2), f"kept, changes, harmed={seen}")

            # 12 ----------------------------------------------------------
            def late(route):                    # the server's own part: test_file_replaced_before_the_answer
                r = route.fetch()
                shutil.copyfile(SRC, out)
                route.fulfill(response=r, json={**r.json(), "unsaved": True})
            out.unlink()                        # 「保存全部修改」 is grey while the saved file is there
            page_to(pg2, 3)
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            pg2.route("**/save", late)
            pg2.click("#saveBtn")
            expect(result).to_contain_text("请再保存一次")
            pg2.unroute("**/save")
            told = "已保存" not in result.inner_text() and result.get_attribute("class") == "bad"
            page_to(pg2, 2)
            stays = result.is_visible()
            expect(pg2.locator("#saveBtn")).to_be_enabled()
            pg2.click("#saveBtn")
            expect(pg2.locator("#existsDlg")).to_be_visible()
            pg2.click("#existsOverwrite")
            expect(result).to_contain_text("已保存：")
            step("12 file replaced while the save answered: asked to save again, no 已保存",
                 told and stays and "牛肉丸" in page_text(out, 2), f"told={told}, stays={stays}")

            # 13 ----------------------------------------------------------
            page_to(pg2, 2)
            pg2.locator(".run.edited").first.click()
            pg2.fill("#newtext", "牛肉")
            expect(pg2.locator("#writeBtn")).to_be_enabled()
            seen = overlaps(pg2)
            step("13 overlapping actions: locked until the last one ends, then as before",
                 not any(early or wrong for _, early, wrong in seen),
                 "; ".join(f"{n}: too early {sorted(set(e))}, wrong after {w}" for n, e, w in seen if e or w))

            # 14 to 17 ----------------------------------------------------
            bad = writes(pg2, other, out)
            step("14 actions during a write are refused: 已保存 only with the new text in the file", not bad,
                 "; ".join(f"{n}: {k}" for n, k in bad))
            bad = turns(pg2, out) if out.exists() else [("late answer", "step 14 left no file")]
            step("15 late answers and replaced pages do not count", not bad, "; ".join(f"{n}: {k}" for n, k in bad))
            bad = typed_then_saved(pg2, other, out, [(True, 0)])
            step("16 text changed after its preview, then 保存全部修改: saved, or kept and told why", not bad,
                 "; ".join(f"{n}: {k}" for n, k in bad))
            bad = typed_then_saved(pg2, other, out, [(False, 700), (True, 700)])
            step("17 the same well after typing, with and without a preview before", not bad,
                 "; ".join(f"{n}: {k}" for n, k in bad))
            step("18 no page errors", not errors, "; ".join(errors))
            browser.close()

        # 19 --------------------------------------------------------------
        port = (a.url or url).rsplit(":", 1)[1].strip("/")
        lsof = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True,
                              errors="replace").stdout     # lsof cuts "PDF改字" mid-character
        listen = [l.split()[-2] for l in lsof.splitlines()[1:]]
        step("19 listens on 127.0.0.1 only", bool(listen) and all(x.startswith("127.0.0.1:") for x in listen),
             ", ".join(listen))
    finally:
        if server:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    os.chdir(ROOT)
    main()
