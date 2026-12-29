"""The page as the Mac window shows it, in a real browser: home screen, leaving with
unsaved changes, resuming after a crash, undo, zoom, Enter while composing Chinese.

The window is replaced by a fake WebKit message handler that records what the page posts. Needs Playwright:

    python tests/window_page_accept.py [--channel chrome] [--shots DIR]

The new text is 鱼豆腐, which none of the files has: finding it means it was written.
Synthetic PDFs, drafts and saved files go to a temporary directory only. Each case
has its own files, data folder and browser profile; a case that raises is a FAIL
and the rest still run. Exit 1 on any failure.
"""
import argparse
import hashlib
import os
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from playwright.sync_api import sync_playwright  # noqa: E402

import origin_accept  # noqa: E402
import synth  # noqa: E402
from origin_accept import serve, step  # noqa: E402
from pdf_rewrite import server  # noqa: E402
from pdf_rewrite.fonts import LocalFontIndex  # noqa: E402

TIMEOUT = 10000
BRIDGE = """window.__msgs = [];
window.webkit = { messageHandlers: { pdfapp: { postMessage: s => window.__msgs.push(JSON.parse(s)) } } };"""


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


class Case:
    """One case: a browser profile, a data folder and helpers over the page."""

    def __init__(self, browser, port, src, tmp, shots, **ctx):
        self.dir = Path(tempfile.mkdtemp(dir=tmp)).resolve()
        self.src, self.port, self.shots = src, port, shots
        self.app = f"http://127.0.0.1:{port}"
        self.pick = None                       # what the native file dialog "returns"
        self.revealed = []
        self.posts = []
        server.data_dir = self.dir / "data"
        server.pick_file = lambda *a, **k: self.pick
        server._reveal = lambda p: self.revealed.append(str(p))
        self.ctx = browser.new_context(**{"viewport": {"width": 1280, "height": 860}, **ctx})
        self.ctx.set_default_timeout(TIMEOUT)
        self.ctx.add_init_script(BRIDGE)
        self.page = self.new_page()

    def new_page(self):
        pg = self.ctx.new_page()
        self.errors = []
        self.confirm = True                    # answer to the next confirm()
        pg.on("pageerror", lambda e: self.errors.append(str(e)))
        pg.on("dialog", lambda d: d.accept() if self.confirm else d.dismiss())
        pg.on("request", lambda r: r.method == "POST" and self.posts.append(r.url[len(self.app):]))
        return pg

    def end(self):
        self.ctx.close()
        for s in list(server.SESSIONS.values()):
            s.close()
        server.SESSIONS.clear()

    def copy(self, kind="table", name="订单"):
        p = self.dir / f"{name}.pdf"
        shutil.copyfile(self.src[kind], p)
        return p

    def start(self, path=None):
        """Load the page (as the window does); with a path, through a one-time token."""
        q = f"/?open={server.issue_open_token(str(path))}" if path else "/"
        self.page.goto(self.app + q)
        self.ready()
        if path:
            self.wait_open(path)

    def ready(self):
        self.page.wait_for_function("window.PDFApp && window.__msgs.some(m => m.type === 'ready')")

    def wait_open(self, path):
        self.page.wait_for_function("n => document.getElementById('docinfo').textContent.startsWith(n)",
                                    arg=Path(path).name)
        self.page.wait_for_selector("#stage .run")
        self.idle()

    def idle(self):
        """Until the page's own actions are done. (networkidle is no use here: once the page
        has loaded it returns at once, whatever is still being asked.)"""
        self.page.wait_for_timeout(350)        # the 200 ms check timer
        self.page.evaluate("idle()")

    def visible(self, sel):
        return self.page.locator(sel).first.is_visible()

    def text(self, sel):
        return self.page.inner_text(sel)

    def run(self, text):
        return self.page.locator(f'#stage .run[title="{text}"]').first

    def type_new(self, old="素食鸡", new="鱼豆腐"):
        self.run(old).click()
        self.page.wait_for_function("t => document.getElementById('newtext').value === t", arg=old)
        self.page.fill("#newtext", new)
        self.idle()

    def edit(self, old="素食鸡", new="鱼豆腐"):
        """An edit kept in memory: preview is a real /replace."""
        self.type_new(old, new)
        self.page.click("#previewBtn")
        self.page.wait_for_selector("#previews:not([hidden])")
        self.idle()

    def command(self, name):
        self.page.evaluate("n => { window.PDFApp.command(n); }", name)
        self.idle()

    def command_now(self, name):
        """Without waiting for what it started."""
        self.page.evaluate("n => { window.PDFApp.command(n); }", name)

    def leave(self):
        """Call requestLeave without waiting for its answer."""
        self.page.evaluate("""() => { window.__left = undefined; window.__p = window.PDFApp.requestLeave();
                                      window.__p.then(v => { window.__left = v; }); }""")

    def left(self):
        self.page.wait_for_function("window.__left !== undefined")
        return self.page.evaluate("window.__left")

    def last_state(self):
        return self.page.evaluate("window.__msgs.filter(m => m.type === 'state').at(-1)")

    def session(self):
        ss = list(server.SESSIONS.values())
        return ss[-1] if ss else None

    def drafts(self):
        d = server.data_dir / "drafts"
        return sorted(d.glob("*.json")) if d.exists() else []

    def out(self, src):
        return src.with_name(src.stem + "_edited.pdf")

    def shot(self, name):
        if self.shots:
            self.page.screenshot(path=str(self.shots / f"{name}.png"))

    def crash(self):
        """The app dies: only what is on disk is left."""
        for s in list(server.SESSIONS.values()):
            s.close()
        server.SESSIONS.clear()
        self.page.close()
        self.page = self.new_page()


def expect(what, ok, detail=""):
    if not ok:
        raise AssertionError(f"{what} {detail}")


# ------------------------------------------------------------- cases ----

def home_empty(c):
    c.start()
    expect("home shown", c.visible("#home") and c.visible("#homeOpen"))
    expect("editor hidden", not c.visible("#right") and not c.visible("#pager"))
    expect("empty lists hidden", not c.visible("#homeDrafts") and not c.visible("#homeRecents"))
    expect("no path boxes", c.page.locator("#path, #insPath, #openBtn").count() == 0)
    expect("one ready", c.page.evaluate("window.__msgs.filter(m => m.type === 'ready').length") == 1)
    c.shot("01-首页-空")


def open_from_home(c):
    p = c.copy()
    c.start()
    c.page.click("#homeOpen")                              # the dialog is cancelled
    c.idle()
    expect("cancel stays home", c.visible("#home"))
    c.pick = str(p)
    c.page.click("#homeOpen")
    c.wait_open(p)
    expect("home gone", not c.visible("#home"))
    expect("starts on edit text", c.page.locator('#tabs button.on').get_attribute("data-mode") == "replace")
    s = c.last_state()
    expect("state", s["doc"] and not s["dirty"] and not s["canUndo"] and s["name"] == p.name, s)
    expect("clean: save and start-over disabled",
           c.page.is_disabled("#saveBtn") and c.page.is_disabled("#freshBtn"))
    c.shot("02-打开后")


def tabs_apart(c):
    c.start(c.copy())
    b = {m: c.page.locator(f'#tabs button[data-mode="{m}"]').bounding_box()
         for m in ("replace", "find", "add", "sign", "form", "pages")}
    expect("edit and find on one row, next to each other",
           abs(b["replace"]["y"] - b["find"]["y"]) < 2
           and 0 <= b["find"]["x"] - b["replace"]["x"] - b["replace"]["width"] < 24, b)
    first = b["replace"]["y"] + b["replace"]["height"]
    expect("the others on a row below", all(b[m]["y"] >= first - 1 for m in ("add", "sign", "form", "pages")), b)


def recents(c):
    p, gone = c.copy(name="报价单"), c.copy(name="旧文件")
    c.start(gone)
    c.leave()
    c.left()
    c.start(p)
    c.page.click("#homeBtn")
    c.page.wait_for_selector("#home", state="visible")
    names = c.page.locator(".recent").all_inner_texts()
    expect("newest first", len(names) == 2 and "报价单" in names[0] and "旧文件" in names[1], names)
    c.shot("03-首页-最近文件")
    gone.unlink()                                          # listed, but deleted since
    c.page.locator(".recent").nth(1).click()
    c.idle()
    expect("says what went wrong, at home", c.visible("#home") and c.visible("#homeMsg") and c.text("#homeMsg").strip())
    c.page.locator(".recent", has_text="报价单").click()
    c.wait_open(p)


def leave_clean(c):
    c.start(c.copy())
    c.leave()
    expect("no question", c.left() is True and not c.visible("#leaveDlg"))
    expect("home, session closed", c.visible("#home") and not server.SESSIONS)
    expect("state says no document", c.last_state()["doc"] is False, c.last_state())


def leave_cancel(c):
    p = c.copy()
    c.start(p)
    c.edit()
    expect("dirty told to the window", c.last_state()["dirty"] and c.last_state()["canUndo"], c.last_state())
    c.leave()
    c.page.wait_for_selector("#leaveDlg[open]")
    expect("names the file", p.name in c.text("#leaveDlg"))
    c.shot("04-没保存提醒")
    same = c.page.evaluate("window.PDFApp.requestLeave() === window.__p")
    expect("same promise while asking", same)
    c.page.click("#leaveCancel")
    expect("cancel", c.left() is False and c.visible("#right") and c.session().ops)
    c.leave()
    c.page.wait_for_selector("#leaveDlg[open]")
    c.page.keyboard.press("Escape")
    expect("Esc is cancel", c.left() is False and c.session().ops)


def leave_discard(c):
    p = c.copy()
    c.start(p)
    c.edit()
    expect("draft on disk", len(c.drafts()) == 1)
    c.leave()
    c.page.click("#leaveDiscard")
    expect("left", c.left() is True and c.visible("#home"))
    expect("nothing written, draft gone", not c.out(p).exists() and not c.drafts() and not c.visible("#homeDrafts"))


def leave_save(c):
    p = c.copy()
    before = sha(p)
    c.start(p)
    c.edit()
    c.leave()
    c.page.click("#leaveSave")
    expect("left", c.left() is True and c.visible("#home"))
    expect("saved, original same", c.out(p).exists() and sha(p) == before and not c.drafts())
    expect("home says so", c.out(p).name in c.text("#homeMsg"), c.text("#homeMsg"))


def leave_save_exists(c):
    p = c.copy()
    c.out(p).write_bytes(b"mine")
    c.start(p)
    c.edit()
    c.leave()
    c.page.click("#leaveSave")
    c.page.wait_for_selector("#existsDlg[open]")
    c.page.click("#existsCancel")
    expect("cancelling the name question stays", c.left() is False and c.session().ops)
    expect("not overwritten", c.out(p).read_bytes() == b"mine")


def leave_save_fails_check(c):
    p = c.copy()
    c.start(p)
    c.edit()
    real = server._save

    def bad(*a, **k):
        return {**real(*a, **k), "ok": False}
    with mock.patch.object(server, "_save", bad):
        c.leave()
        c.page.click("#leaveSave")
        expect("a failed check is not saved", c.left() is False)
    expect("file and result still shown", c.visible("#right") and c.visible("#result"))


def leave_typed(c):
    """Typed, neither previewed nor written: closing must not lose it silently."""
    p = c.copy()
    c.start(p)
    c.type_new()
    expect("typed counts as unsaved", c.last_state()["dirty"], c.last_state())
    c.leave()
    c.page.wait_for_selector("#leaveDlg[open]")
    c.page.click("#leaveSave")
    expect("left", c.left() is True)
    import pymupdf
    with pymupdf.open(c.out(p)) as d:
        expect("typed text is in the file", d[0].search_for("鱼豆腐"))


def leave_typed_too_wide(c):
    p = c.copy()
    c.start(p)
    c.type_new("鸡鸡", "素食鸡块素食鸡块")
    c.leave()
    c.page.click("#leaveSave")
    expect("cannot be written: stays, with a reason", c.left() is False and c.text("#msg").strip())
    expect("the typed text is still there", c.page.input_value("#newtext") == "素食鸡块素食鸡块")
    expect("nothing written", not c.out(p).exists())


def open_other(c):
    a, b = c.copy(name="甲"), c.copy(name="乙")
    c.start(a)
    c.edit()
    c.pick = None
    c.page.click("#pickBtn")
    c.idle()
    expect("dialog cancelled: no question, still open",
           not c.visible("#leaveDlg") and c.text("#docinfo").startswith(a.name))
    c.page.evaluate("t => { window.PDFApp.openToken(t); }", server.issue_open_token(str(b)))
    c.page.wait_for_selector("#leaveDlg[open]")
    c.page.click("#leaveCancel")
    c.idle()
    expect("cancel keeps the first file", c.text("#docinfo").startswith(a.name) and c.session().ops)
    c.pick = str(b)
    c.page.click("#pickBtn")
    c.page.wait_for_selector("#leaveDlg[open]")
    c.page.click("#leaveDiscard")
    c.wait_open(b)
    expect("only the second is open", [Path(s.path).name for s in server.SESSIONS.values()] == [b.name])


def bad_token(c):
    c.page.goto(f"{c.app}/?open=no-such-token")
    c.ready()
    expect("home with the reason", c.visible("#home") and "失效" in c.text("#homeMsg"), c.text("#homeMsg"))
    expect("token not left in the address", c.page.url == f"{c.app}/")


def crash_resume(c):
    p = c.copy()
    before = sha(p)
    c.start(p)
    c.edit()
    c.crash()
    c.start()
    expect("offered first", c.visible("#homeDrafts") and p.stem in c.text(".draft"))
    top = c.page.locator("#homeDrafts").bounding_box()["y"]
    expect("above the open button", top < c.page.locator("#homeOpen").bounding_box()["y"])
    c.shot("05-意外退出后")
    c.page.click(".draft .resume")
    c.wait_open(p)
    expect("the edit is back and unsaved", c.run("鱼豆腐").count() == 1 and c.last_state()["dirty"])
    c.command("save")
    c.page.wait_for_selector("#result:not([hidden])")
    expect("saves", c.out(p).exists() and sha(p) == before and not c.drafts())


def crash_discard(c):
    c.start(c.copy())
    c.edit()
    c.crash()
    c.start()
    c.confirm = False
    c.page.click(".draft .discard")
    c.idle()
    expect("asked first", len(c.drafts()) == 1 and c.visible("#homeDrafts"))
    c.confirm = True
    c.page.click(".draft .discard")
    c.idle()
    expect("gone", not c.drafts() and not c.visible("#homeDrafts"))


def crash_original_changed(c):
    p = c.copy()
    c.start(p)
    c.edit()
    c.crash()
    shutil.copyfile(c.src["form"], p)
    c.start()
    c.page.click(".draft .resume")
    c.idle()
    expect("reason shown, draft kept",
           c.visible("#home") and c.text("#homeMsg").strip() and c.visible(".draft") and len(c.drafts()) == 1)


def crash_open_same(c):
    """After a crash the same file is opened from Finder: the old changes are offered there."""
    p = c.copy()
    c.start(p)
    expect("no bar normally", not c.visible("#draftBar"))
    c.edit()
    c.crash()
    c.start(p)
    expect("bar shown, nothing applied yet", c.visible("#draftBar") and not c.session().ops)
    c.shot("06-再打开同一份")
    c.page.click("#draftBarResume")
    c.page.wait_for_selector('#stage .run[title="鱼豆腐"]')
    c.idle()
    expect("resumed, bar gone, one session",
           not c.visible("#draftBar") and c.session().ops and len(server.SESSIONS) == 1)


def reload_keeps(c):
    """The web process died and the window loads / again: same file, same changes."""
    p = c.copy()
    c.start(p)
    c.edit()
    sid = c.session().id
    c.page.goto(c.app + "/")
    c.ready()
    c.wait_open(p)
    expect("same session", c.session().id == sid and len(server.SESSIONS) == 1 and c.run("鱼豆腐").count() == 1)


def save_and_reveal(c):
    p = c.copy()
    c.start(p)
    expect("nothing to show yet", not c.visible("#revealBtn"))
    c.edit()                                               # previewed: ⌘S keeps it
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    s = c.last_state()
    expect("saved state", s["saved"] and not s["dirty"], s)
    expect("nothing left to save", c.page.is_disabled("#saveBtn"))
    c.shot("07-保存后")
    c.page.click("#revealBtn")
    c.idle()
    expect("shown in Finder", c.revealed == [str(c.out(p))], c.revealed)
    c.edit("乌鸡蛋", "鱼豆腐")
    expect("hidden after another change", not c.visible("#revealBtn") and not c.last_state()["saved"])


def save_typed(c):
    p = c.copy()
    c.start(p)
    c.type_new()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    expect("⌘S writes what was typed", len(c.session().ops) == 1 and c.out(p).exists())


def undo_two_kinds(c):
    c.start(c.copy())
    c.edit()
    c.run("乌鸡蛋").click()                                # drops the preview; write one for real
    c.idle()
    expect("preview dropped", not c.session().ops)
    c.type_new()
    c.page.click("#writeBtn")
    c.page.wait_for_selector("#result:not([hidden])")
    c.idle()
    c.run("乌鸡蛋").click()
    c.idle()
    c.page.locator("#newtext").press("End")
    c.page.keyboard.type("x")
    c.idle()
    c.command("undo")
    expect("typing undone, edit kept", c.page.input_value("#newtext") == "乌鸡蛋" and len(c.session().ops) == 1,
           (c.page.input_value("#newtext"), len(c.session().ops)))
    c.command("undo")                                      # still focused, nothing typed
    expect("then the edit", not c.session().ops and c.run("素食鸡").count() == 1)
    expect("unsaved again (the saved file has the edit)", c.last_state()["dirty"] and not c.last_state()["canUndo"])


def composing(c):
    c.start(c.copy())
    c.type_new()
    n = len(c.posts)
    for init in ("{key: 'Enter', isComposing: true, bubbles: true}", "{key: 'Enter', keyCode: 229, bubbles: true}"):
        c.page.evaluate(f"document.getElementById('newtext').dispatchEvent(new KeyboardEvent('keydown', {init}))")
    c.idle()
    expect("Enter that picks a pinyin word does nothing", "/replace" not in c.posts[n:], c.posts[n:])
    c.page.press("#newtext", "Enter")
    c.idle()
    expect("a plain Enter still previews", "/replace" in c.posts[n:])
    c.command("find")
    c.page.fill("#findQ", "鸡")
    n = len(c.posts)
    c.page.evaluate("""document.getElementById('findQ').dispatchEvent(
        new KeyboardEvent('keydown', {key: 'Enter', isComposing: true, bubbles: true}))""")
    c.idle()
    expect("same in find", "/find" not in c.posts[n:])


def find_command(c):
    c.start(c.copy())
    c.command("find")
    expect("find shown and focused", c.visible("#pane-find")
           and c.page.evaluate("document.activeElement.id") == "findQ")
    c.page.fill("#findQ", "鸡")
    c.page.fill("#findRep", "鸭")
    c.page.click("#findBtn")
    c.page.wait_for_selector(".hrow")
    c.idle()
    c.shot("08-查找替换")
    c.page.click("#findApply")
    c.idle()
    expect("replaced", c.session().ops and c.last_state()["dirty"])
    c.command("undo")
    expect("one undo takes the batch back", not c.session().ops)


def zoom(c):
    c.start(c.copy())
    c.type_new()

    def measure():
        i, r = c.page.locator("#pageImg").bounding_box(), c.run("乌鸡蛋").bounding_box()
        return i["width"], (r["x"] - i["x"]) / i["width"], (r["y"] - i["y"]) / i["height"], r["width"] / i["width"]
    a = measure()
    c.command("zoomIn")
    b = measure()
    expect("125%", abs(b[0] / a[0] - 1.25) < 0.01 and "125" in c.text("#zoomLabel"), (a, b))
    expect("boxes stay on their words", all(abs(x - y) < 0.004 for x, y in zip(a[1:], b[1:])), (a, b))
    expect("typed text survives", c.page.input_value("#newtext") == "鱼豆腐"
           and c.page.locator("#stage .run.selected").count() == 1)
    natural = c.page.evaluate("document.getElementById('pageImg').naturalWidth")
    expect("sharp on Retina", natural >= b[0] * 2 * 0.95 or natural >= 595 / 72 * 300 - 5, (natural, b[0]))
    for _ in range(9):
        c.command("zoomOut")
    expect("stops at 50%", "50" in c.text("#zoomLabel") and abs(measure()[0] / a[0] - 0.5) < 0.01)
    c.page.click("#zoomIn")
    c.command("zoomReset")
    expect("back to 100%", abs(measure()[0] - a[0]) < 1)
    c.command("zoomIn")
    c.command("zoomIn")                                    # 150%: a click must land where it is drawn
    c.page.click('#tabs button[data-mode="add"]')
    c.idle()
    i = c.page.locator("#pageImg").bounding_box()
    k = i["width"] / 595
    c.page.locator("#pageImg").click(position={"x": 200 * k, "y": 400 * k}, force=True)
    c.idle()
    x, y = c.page.evaluate("st.addPt")
    expect("click position at 150%", abs(x - 200) < 1.5 and abs(y - 400) < 1.5, (x, y))


def draft_fail(c):
    c.start(c.copy())
    expect("no warning normally", not c.visible("#draftWarn"))
    d = server.data_dir / "drafts"
    shutil.rmtree(d, ignore_errors=True)
    d.write_text("not a folder")
    c.edit()
    expect("the edit works and the warning shows", c.session().ops and c.visible("#draftWarn"))


def drop_other(c):
    c.start(c.copy())
    prevented = c.page.evaluate("""() => {
        const dt = new DataTransfer(); dt.items.add(new File(['x'], 'a.docx'));
        const over = new DragEvent('dragover', {bubbles: true, cancelable: true, dataTransfer: dt});
        const drop = new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: dt});
        document.getElementById('viewport').dispatchEvent(over);
        document.getElementById('viewport').dispatchEvent(drop);
        return over.defaultPrevented && drop.defaultPrevented; }""")
    expect("refused with a word", prevented and "PDF" in c.text("#msg"), c.text("#msg"))


def nothing_open(c):
    c.start()
    for n in ("save", "undo", "redo", "find", "zoomIn", "zoomOut", "zoomReset", "reveal"):
        c.command(n)
    expect("still home, nothing sent", c.visible("#home") and not [p for p in c.posts if p != "/sig/upload"], c.posts)


def narrow(c):
    c.start(c.copy())
    c.type_new()
    over = c.page.evaluate("document.documentElement.scrollWidth - innerWidth")
    expect("no sideways page scroll", over <= 0, over)
    cut = c.page.evaluate("""[...document.querySelectorAll('button')].filter(b => b.offsetParent
        && (b.scrollWidth > b.clientWidth + 1 || b.getBoundingClientRect().right > innerWidth + 1)).map(b => b.id || b.textContent)""")
    expect("no cut buttons", not cut, cut)
    c.shot("09-窄窗口")


def dark(c):
    c.start(c.copy())
    c.type_new()
    low = c.page.evaluate("""() => {
        const lum = s => { const [r, g, b] = s.match(/[\\d.]+/g).map(Number).map(v => { v /= 255;
            return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }); return .2126 * r + .7152 * g + .0722 * b; };
        const bg = e => { for (; e; e = e.parentElement) { const c = getComputedStyle(e).backgroundColor;
            const m = c.match(/[\\d.]+/g).map(Number); if (m.length < 4 || m[3] > .9) return c; } return 'rgb(255,255,255)'; };
        return ['#docinfo', '#newtext', '#orig', '#saveBtn', '#tabs button:not(.on)', '#pageLabel', '#undoBtn'].map(q => {
            const e = document.querySelector(q), a = lum(getComputedStyle(e).color), b = lum(bg(e));
            return [q, (Math.max(a, b) + .05) / (Math.min(a, b) + .05)]; }).filter(x => x[1] < 4.5); }""")
    expect("readable in dark mode", not low, low)
    body = c.page.evaluate("getComputedStyle(document.body).backgroundColor")
    expect("is dark", sum(int(v) for v in body.strip("rgba()").split(",")[:3]) < 200, body)
    c.shot("10-深色")
    c.page.click("#homeBtn")
    if c.visible("#leaveDlg"):
        c.page.click("#leaveDiscard")
    c.page.wait_for_selector("#home", state="visible")
    c.idle()
    c.shot("11-深色首页")


def overlapping(c):
    """Clicking a run while the typing check is still out: two actions at once, the later one ends last."""
    c.start(c.copy())
    held = ["homeBtn", "pickBtn", "homeOpen", "revealBtn", "draftBarResume", "draftBarDiscard"]
    c.page.evaluate("""() => { const wait = ms => () => new Promise(r => setTimeout(r, ms));
                               guard(wait(200))(); guard(wait(500))(); }""")
    expect("off while busy", c.page.is_disabled("#homeBtn"))
    c.page.wait_for_timeout(300)
    expect("still off while the second runs", c.page.is_disabled("#homeBtn"))
    c.idle()
    stuck = [i for i in held if c.page.is_disabled("#" + i)]
    expect("on again afterwards", not stuck, stuck)
    c.edit()
    c.page.click("#homeBtn")
    c.page.wait_for_selector("#leaveDlg[open]")


# Words for people who build this, never for the person using it (acceptance.md, item 7).
JARGON = (r"端口|内存|副本|服务进程|路径|子集|代号|接口|\bindex\b|\bpt\b|\d\s*pt\b|compare|verify|\bfail|expected|"
          r"changed_pages|token|localhost|127\.0\.0\.1|undefined|\bNaN\b|\[object|\bHTTP\b|\bbbox\b|\bnull\b")
SHOWN = """() => {
    const seen = e => e.checkVisibility({visibilityProperty: true});
    const out = [document.title, document.body.innerText];
    for (const e of document.querySelectorAll('[title],[placeholder],[aria-label],[alt]'))
        if (seen(e)) for (const a of ['title', 'placeholder', 'aria-label', 'alt']) out.push(e.getAttribute(a) || '');
    return out.filter(Boolean); }"""


def plain_words(c):
    """No technical word in any text, tooltip or hint, in each state the user can reach here."""
    found = []

    def look(where):
        shown = c.page.evaluate(SHOWN)
        expect(f"something to read: {where}", len("".join(shown)) > 40)
        for t in shown:
            found.extend((where, m.group(0), t[max(0, m.start() - 15):m.end() + 15])
                         for m in re.finditer(JARGON, t, re.I))

    p = c.copy("form")
    c.start()
    look("home")
    c.start(p)
    look("opened")
    for m in ("find", "add", "sign", "form", "pages", "replace"):
        c.page.click(f'#tabs button[data-mode="{m}"]')
        c.idle()
        look(m)
    c.start(c.copy(name="报价"))
    c.type_new("鸡鸡", "素食鸡块素食鸡块")
    look("too wide")
    c.type_new("素食鸡", "素食🐔")
    look("no such character")
    c.page.fill("#newtext", "鱼豆腐")
    c.idle()
    c.page.click("#previewBtn")
    c.page.wait_for_selector("#previews:not([hidden])")
    c.idle()
    look("preview")
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    details = c.page.locator("details", has=c.page.locator("summary", has_text="核对明细"))
    details.evaluate("e => { e.open = true; }")
    expect("the details are open", "字体" in details.inner_text(), details.inner_text())
    look("saved, details open")
    c.page.route("**/check", lambda r: r.fulfill(status=500, body="x"))
    c.run("乌鸡蛋").click()
    c.page.fill("#newtext", "鱼豆")
    c.idle()
    expect("the failure is shown", "没有成功" in c.page.evaluate("document.body.innerText"))
    look("an unexpected failure")
    expect("plain words only", not found, found)


def save_then_replace(c):
    """Saved; then another program replaces the file. The page still thinks all is saved."""
    p = c.copy()
    c.start(p)
    c.edit()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    expect("saved", not c.last_state()["dirty"] and c.visible("#result"), c.last_state())
    c.out(p).write_bytes(b"someone else's")
    return p


def replaced_then_leave(c):
    p = save_then_replace(c)
    expect("the page has not noticed", not c.last_state()["dirty"])
    c.leave()
    c.page.wait_for_selector("#leaveDlg[open]")
    expect("title marked, 已保存 gone, draft back", c.last_state()["dirty"] and not c.last_state()["saved"]
           and not c.visible("#result") and not c.visible("#revealBtn") and len(c.drafts()) == 1, c.last_state())
    c.shot("12-保存的文件被换掉后关窗")
    c.page.click("#leaveCancel")
    expect("cancel keeps it", c.left() is False and c.session().ops)
    c.leave()
    c.page.click("#leaveSave")
    c.page.wait_for_selector("#existsDlg[open]")           # not ours any more: asks before overwriting
    c.page.click("#existsCancel")
    expect("still open, the other file untouched",
           c.left() is False and c.session().ops and c.out(p).read_bytes() == b"someone else's")


def replaced_then_back(c):
    """Coming back to the window is enough for the title to be right."""
    save_then_replace(c)
    c.page.evaluate("dispatchEvent(new Event('focus'))")
    c.page.wait_for_function("window.__msgs.filter(m => m.type === 'state').at(-1).dirty")
    expect("已保存 gone, saving possible", not c.visible("#result") and not c.visible("#revealBtn")
           and c.page.is_enabled("#saveBtn"))


def leave_waits_for_newest(c):
    """Closing while the same question is already out must not decide on the old answer."""
    save_then_replace(c)
    c.page.evaluate("""() => { const real = api; let n = 0;
        api = async (m, u, b) => { const r = await real(m, u, b);
            if (u.startsWith('/state/') && ++n === 2) await new Promise(f => setTimeout(f, 600));
            return r; };
        window.__p = window.PDFApp.requestLeave(); window.__p.then(v => { window.__left = v; });
        setTimeout(() => dispatchEvent(new Event('focus')), 0); }""")
    c.page.wait_for_selector("#leaveDlg[open]")
    c.page.click("#leaveCancel")
    expect("stays", c.left() is False and c.session().ops)


def state_unanswered(c):
    c.start(c.copy())
    c.edit()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    c.page.route("**/state/*", lambda r: r.fulfill(status=500, body="x"))
    c.leave()
    c.page.wait_for_selector("#leaveDlg[open]")
    c.page.click("#leaveDiscard")
    expect("can still leave", c.left() is True and c.visible("#home"))


def replaced_then_page(c):
    """Only turning the page, never leaving the window."""
    p = save_then_replace(c)
    c.page.click("#next")
    c.idle()
    expect("replaced: 已保存 gone", c.last_state()["dirty"] and not c.visible("#result"), c.last_state())
    c.out(p).unlink()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    c.out(p).unlink()
    c.page.click("#prev")
    c.idle()
    expect("deleted: 已保存 gone", c.last_state()["dirty"] and not c.visible("#result"), c.last_state())


def replaced_during_save(c):
    """Replaced after the server checked it, before the page hears that it was saved."""
    p = c.copy()
    c.start(p)
    c.edit()

    def late(route):
        answer = route.fetch()
        c.out(p).write_bytes(b"someone else's")
        route.fulfill(response=answer)
    c.page.route("**/save", late)
    c.command("save")
    c.idle()
    expect("not shown as saved", c.last_state()["dirty"] and not c.last_state()["saved"]
           and not c.visible("#result"), c.last_state())


def leave_save_replaced(c):
    """「保存」 when leaving, and the file is replaced before the window closes: not saved, so not left."""
    p = c.copy()
    c.start(p)
    c.edit()

    def stays(what):
        c.leave()
        c.page.click("#leaveSave")
        expect(f"{what}: stays", c.left() is False and c.visible("#right") and not c.visible("#home"))
        c.idle()
        said = c.text("#msg") + (c.text("#result") if c.visible("#result") else "")
        expect(f"{what}: says so", "没有保存住" in said and "已保存" not in said, said)
        expect(f"{what}: the change and its draft are kept",
               c.session().ops and len(c.drafts()) == 1 and c.last_state()["dirty"] and not c.last_state()["saved"],
               c.last_state())

    def late(route):                                       # after the answer that it was saved
        answer = route.fetch()
        c.out(p).write_bytes(b"someone else's")
        route.fulfill(response=answer)
    c.page.route("**/save", late)
    stays("replaced after the answer")
    c.shot("13-离开时没有保存住")
    c.page.unroute("**/save")
    c.out(p).unlink()
    real = server._unsaved

    def early(s):                                          # before it: the answer itself says unsaved
        c.out(p).unlink(missing_ok=True)
        return real(s)
    save = server._save
    with mock.patch.object(server, "_save", lambda s, *a, **k: {**save(s, *a, **k), "unsaved": early(s)}):
        c.posts.clear()
        stays("deleted before the answer")
        expect("known from the answer: not even tried to close", "/save" in c.posts and "/close" not in c.posts, c.posts)
    c.leave()
    c.page.click("#leaveSave")
    expect("then it can be saved", c.left() is True and c.out(p).exists() and not c.drafts())


def leave_clean_replaced(c):
    """Nothing to save when asked; replaced before the file is closed."""
    p = c.copy()
    c.start(p)
    c.edit()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")

    def late(route):
        c.out(p).write_bytes(b"someone else's")
        route.continue_()
    c.page.route("**/close", late)
    c.leave()
    expect("stays, with the change", c.left() is False and c.session().ops and len(c.drafts()) == 1)
    expect("says so", "没有保存住" in c.text("#msg"), c.text("#msg"))


HOLD = """url => { const real = api; window.held = false;
    api = async (m, u, b) => { const r = await real(m, u, b);
        if (u === url) { window.held = true; await new Promise(f => { window.release = f; }); api = real; }
        return r; }; }"""


def type_while_saving(c):
    """A real keyboard and mouse while the save is out: nothing goes in, so nothing gets lost."""
    p = c.copy("form")
    c.start(p)

    def during(what, url, start, field):
        c.page.evaluate(HOLD, url)
        c.page.locator(field).focus()
        start()
        c.page.wait_for_function("window.held")
        before = c.page.input_value(field)               # empty when it went into the copy already
        c.page.keyboard.type("999")
        b = c.page.locator(field).bounding_box()
        c.page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        c.page.keyboard.type("999")
        now = c.page.input_value(field)
        c.page.evaluate("release()")
        c.idle()
        expect(f"{what}: nothing typed meanwhile", now == before, (before, now))
        expect(f"{what}: usable again", not c.page.evaluate("document.querySelector('main').inert"))

    c.page.click('#tabs button[data-mode="form"]')
    c.idle()
    row = c.page.locator('.frow[data-name="name"] input')
    row.fill("Alice")
    during("form, saved", "/save", lambda: c.command_now("save"), '.frow[data-name="name"] input')
    row.fill("Bob")
    c.idle()
    during("form, filled in", "/fields", lambda: c.page.evaluate("$('formBtn').click()"),
           '.frow[data-name="name"] input')
    expect("the values went in", c.page.input_value('.frow[data-name="name"] input') == "Bob")

    q = c.copy(name="表格")
    c.leave()
    c.page.click("#leaveDiscard")
    c.left()
    c.start(q)
    c.page.click('#tabs button[data-mode="add"]')
    c.idle()
    c.page.locator("#pageImg").click(position={"x": 300, "y": 600}, force=True)
    c.page.fill("#addText", "Hello")
    c.idle()
    during("add", "/add", lambda: c.page.evaluate("$('addBtn').click()"), "#addText")
    c.page.click('#tabs button[data-mode="replace"]')
    c.idle()
    c.type_new()
    during("edit, written", "/save", lambda: c.page.evaluate("$('writeBtn').click()"), "#newtext")
    c.type_new("乌鸡蛋", "鸡蛋")
    during("edit, saved", "/save", lambda: c.command_now("save"), "#newtext")
    expect("all three are saved", len(c.session().ops) == 3 and not c.last_state()["dirty"], c.last_state())
    import pymupdf
    with pymupdf.open(c.out(q)) as d:
        expect("and in the file", d[0].search_for("鱼豆腐") and not d[0].search_for("999"))
    c.type_new("鱼豆腐", "素食鸡")                          # the save is cancelled: go on typing where one was
    c.out(q).write_bytes(b"mine")
    c.page.locator("#newtext").press("End")
    c.command_now("save")
    c.page.wait_for_selector("#existsDlg[open]")
    c.page.click("#existsCancel")
    c.idle()
    expect("cancelled: kept, unsaved", c.session().ops and c.last_state()["dirty"], c.last_state())


def leave_tab_while_writing(c):
    """The page image of a write is slow, and another tab, page or word is clicked: the edit still gets written."""
    import pymupdf
    for what in ('#tabs button[data-mode="pages"]', "#next", '#stage .run[title="乌鸡蛋"]'):
        p = c.copy(name="慢" + str(len(c.posts)))
        c.start(p)
        c.type_new()
        held, free = [], []
        c.page.route("**/page/**", lambda route: route.continue_() if free else held.append(route))
        b = c.page.locator(what).first.bounding_box()
        c.page.evaluate("$('writeBtn').click()")
        for _ in range(100):
            if held:
                break
            c.page.wait_for_timeout(50)
        expect(f"{what}: the image is held", held)
        c.page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        c.page.wait_for_timeout(300)
        free.append(1)
        for route in held:
            route.continue_()
        c.idle()
        c.page.unroute("**/page/**")
        with pymupdf.open(c.out(p)) as d:
            expect(f"{what}: written", d[0].search_for("鱼豆腐") and len(c.session().ops) == 1)
        expect(f"{what}: says so", c.visible("#result") and "已保存" in c.text("#result"), c.text("#msg"))


def composing_while_saving(c):
    """⌘S in the middle of a pinyin word: the word is finished first and saved with the rest."""
    p = c.copy()
    c.start(p)
    c.run("素食鸡").click()
    c.idle()
    ev = "t => document.getElementById('newtext').dispatchEvent(new CompositionEvent(t, {bubbles: true}))"
    c.page.evaluate(ev, "compositionstart")
    c.page.fill("#newtext", "niu'rou")                      # the letters are in the box while choosing
    c.idle()
    c.command_now("save")
    c.page.wait_for_timeout(400)
    expect("the word is not cut off", c.page.evaluate(
        "!document.querySelector('main').inert && document.activeElement.id === 'newtext'")
        and "/save" not in c.posts, c.posts)
    c.page.fill("#newtext", "鱼豆腐")
    c.page.evaluate(ev, "compositionend")
    c.page.wait_for_selector("#revealBtn", state="visible")
    c.idle()
    import pymupdf
    with pymupdf.open(c.out(p)) as d:
        expect("the finished word is in the file", d[0].search_for("鱼豆腐"))


def composing_then_tab(c):
    """⌘S in the middle of a pinyin word, then at once a click on a tab. Leaving the box ends the word,
    as macOS does; the word is in the file and the click did not take it away."""
    import pymupdf
    p = c.copy()
    c.start(p)
    c.run("素食鸡").click()
    c.idle()
    c.page.evaluate("""() => { const t = $('newtext'), ev = n => t.dispatchEvent(new CompositionEvent(n, {bubbles: true}));
        t.addEventListener('blur', () => { t.value = '鱼豆腐'; t.dispatchEvent(new Event('input', {bubbles: true}));
                                           ev('compositionend'); }, {once: true});
        ev('compositionstart'); }""")
    c.page.fill("#newtext", "niu'rou")
    c.idle()
    b = c.page.locator('#tabs button[data-mode="pages"]').bounding_box()
    c.command_now("save")
    c.page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
    c.page.wait_for_selector("#revealBtn", state="visible")
    c.idle()
    with pymupdf.open(c.out(p)) as d:
        expect("the finished word is in the file", d[0].search_for("鱼豆腐"))
    expect("not undone", "/undo" not in c.posts and len(c.session().ops) == 1, c.posts)
    expect("open again", not c.page.evaluate("document.querySelector('main').inert || holding || running"))


def changed_after_preview(c):
    """Typed again after a preview, then saved before the check that typing starts (200 ms): what is in
    the box is written, or, too wide, it stays there and nothing says 已保存."""
    import pymupdf
    long = "素食鸡块和天花板蓝莓素食鸡块和天花板蓝莓"
    for i, new in enumerate(("鱼豆", long)):
        p = c.copy(name=f"订单{i}")
        was = sha(p)
        c.start(p)
        c.edit()
        c.page.evaluate("""t => { $('newtext').value = t; $('newtext').dispatchEvent(new Event('input', {bubbles: true}));
                                  $('saveBtn').click(); }""", new)
        c.idle()
        if new == long:
            expect("too wide: kept, said, not saved", c.page.input_value("#newtext") == long and c.page.is_enabled("#newtext")
                   and c.text("#msg") and not c.visible("#result") and c.last_state()["dirty"], c.text("#msg"))
            c.page.fill("#newtext", "鱼豆")
            c.idle()
            c.page.click("#writeBtn")
            c.idle()
        with pymupdf.open(c.out(p)) as d:
            expect(f"{new[:2]}: in the file", d[0].search_for("鱼豆") and not d[0].search_for("鱼豆腐"))
        expect("says so, original untouched", c.visible("#result") and sha(p) == was)


def typed_after_save(c):
    c.start(c.copy())
    c.edit()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    c.type_new("乌鸡蛋", "鸡蛋")
    expect("已保存 not next to unsaved words", c.last_state()["dirty"] and not c.visible("#result"))
    c.page.fill("#newtext", "乌鸡蛋")
    c.idle()
    expect("back when nothing is unsaved", not c.last_state()["dirty"] and c.visible("#result"))


def nothing_gets_in(c):
    """Every way in while a write is out, with the real mouse and keyboard: the page asks the server
    nothing and shows the same as before. Afterwards the same places work again."""
    pg = c.page
    go = lambda mode: (pg.click(f'#tabs button[data-mode="{mode}"]'), c.idle())
    c.start(c.copy())
    go("add")                                              # something on the page to click: added words
    pg.locator("#pageImg").click(position={"x": 300, "y": 600}, force=True)
    pg.fill("#addText", "鸡蛋")
    c.idle()
    pg.click("#addBtn")
    c.idle()
    pg.evaluate("$('banner').hidden = false")              # as on a Mac without Word
    spy = """() => { const real = api; window.asked = [];
        api = (m, u, b) => { window.asked.push(u); return real(m, u, b); }; }"""
    pg.evaluate(spy)
    look = """() => JSON.stringify([st.mode, st.pos, !!st.sel && st.sel.text, st.selItem && st.selItem.op, st.addPt,
        st.sigPt, st.selField, [...st.pgSel], [...st.find.on], st.find.cur, st.edits, drawn,
        [...document.querySelectorAll('main input, main select')].map(e => e.type === 'checkbox' ? e.checked : e.value)])"""
    # What can be clicked in each mode, besides the tabs and the added words.
    inside = {"replace": [".run", "#newtext"],
              "find": [".hit", ".hrow", ".hrow input", "#findQ", "#findRep", "#findCase"],
              "add": ["#pageImg", "#addText"],
              "sign": ["#pageImg", "#sigpad", "#sigWidth", "#sigWhite", "#sigUseDrawn", "#sigPick", "#sigClear"],
              "pages": [".thumb", "#insRanges", "#splitRanges"],
              "form": [".field", ".frow input", ".frow select"]}
    tabs = [f'#tabs button[data-mode="{m}"]' for m in inside]
    seen, bad = 0, []
    for mode, places in inside.items():
        if mode == "form":                                 # the only file with boxes to fill in; nothing added there
            c.start(c.copy("form", "表单"))
            pg.evaluate("$('banner').hidden = false")
            pg.evaluate(spy)
        else:
            places = places + [".item"]
        go(mode)
        if mode == "find":
            pg.fill("#findQ", "鸡")
            pg.click("#findBtn")
            c.idle()
        if mode == "add":
            pg.locator("#pageImg").click(position={"x": 200, "y": 500}, force=True)
            c.idle()
        for sel in places + [*tabs, "#rescanBtn", "#homeBtn", "#pickBtn", "#freshBtn", "#undoBtn", "#next"]:
            spot = pg.locator(sel).first
            expect(f"{mode}: {sel} is there", spot.count())
            spot.scroll_into_view_if_needed()
            pg.evaluate("""() => { window.asked.length = 0;
                guard(() => saving(() => new Promise(f => { window.release = f; })))(); }""")
            before = pg.evaluate(look)
            b = spot.bounding_box()
            x, y = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
            pg.mouse.dblclick(x, y)
            pg.mouse.move(x, y)                            # a thumbnail dragged, a signature drawn
            pg.mouse.down()
            pg.mouse.move(x + 60, y + 15, steps=4)
            pg.mouse.up()
            pg.keyboard.type("9")
            pg.keyboard.press("Enter")
            for name in ("save", "undo", "find", "open"):
                c.command_now(name)
            pg.wait_for_timeout(250)                       # longer than the check that typing starts
            if pg.evaluate("asked.length") or pg.evaluate(look) != before:
                bad.append((mode, sel, pg.evaluate("asked"), before, pg.evaluate(look)))
            pg.evaluate("release()")
            c.idle()
            seen += 1
    expect(f"nothing gets in ({seen} places)", not bad, bad[:3])
    for sel, mode in zip(tabs, inside):                    # not simply dead: the same clicks work now
        b = pg.locator(sel).bounding_box()
        pg.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        c.idle()
        expect(f"{mode} works again", pg.evaluate("st.mode") == mode)
    expect("fonts can be checked again", pg.is_enabled("#rescanBtn"))


def lock_opens(c):
    """The lock goes away however the write ends: an error, a picture that does not load, pages turned quickly."""
    import pymupdf
    p = c.copy()
    c.start(p)
    pg = c.page

    def free(what):
        pg.wait_for_function("!running && !holding")       # with a time limit, unlike idle()
        c.idle()
        s = pg.evaluate("[document.querySelector('main').inert, holding, running, $('homeBtn').disabled, $('rescanBtn').disabled]")
        expect(f"{what}: open again", s == [False, 0, 0, False, False], s)

    for url in ("**/replace", "**/save"):                  # refused by the server, then no answer at all
        for end in (lambda r: r.fulfill(status=500, json={"detail": "没有写成"}), lambda r: r.abort()):
            c.type_new()
            pg.route(url, end)
            pg.click("#writeBtn")
            free(f"{url} fails")
            pg.unroute(url)
            expect("says so, words kept", c.text("#msg") and pg.input_value("#newtext") == "鱼豆腐"
                   and not c.visible("#result") and not c.out(p).exists(), c.text("#msg"))
            pg.click("#prev") if pg.is_enabled("#prev") else pg.click("#next")
            c.idle()
            if "第 1 " not in c.text("#pageLabel"):
                pg.click("#prev")
                c.idle()
    c.type_new()
    pg.route("**/page/**", lambda r: r.abort())            # no picture: the words are still written
    pg.click("#writeBtn")
    free("no picture")
    pg.unroute("**/page/**")
    with pymupdf.open(c.out(p)) as d:
        expect("written without a picture", d[0].search_for("鱼豆腐") and c.visible("#result"))
    held, go = [], []
    pg.route("**/page/**", lambda r: r.continue_() if go else held.append(r))
    pg.evaluate("() => { for (const i of [1, 0, 1, 0, 1]) guard(() => showPage(i))(); }")
    pg.wait_for_timeout(300)
    go.append(1)
    for r in held:
        try:
            r.continue_()
        except Exception:                                  # the page itself gave up on a replaced picture
            pass
    free("pages turned quickly")
    expect("the last one is shown", "第 2 " in c.text("#pageLabel"))
    pg.click("#prev")
    c.idle()
    c.type_new("乌鸡蛋", "鸡蛋")                            # and the next write works
    pg.evaluate("$('saveBtn').click()")
    free("next write")
    with pymupdf.open(c.out(p)) as d:
        expect("both are in the file", d[0].search_for("鱼豆腐") and not d[0].search_for("乌鸡蛋"))


def typed_just_before(c):
    """「写入」 before the check that typing starts (200 ms), and the save fails: the check waits for the end
    of the write, and its answer does not take the message away."""
    c.start(c.copy())
    c.edit()
    pg = c.page
    pg.evaluate("""() => { const real = api; window.asked = [];
        api = async (m, u, b) => { window.asked.push(u); if (u !== '/save') return real(m, u, b);
            await new Promise(f => setTimeout(f, 600)); window.asked.push('failed'); throw new Error('没有写成'); };
        $('newtext').value = '鱼豆'; $('newtext').dispatchEvent(new Event('input', { bubbles: true }));
        $('writeBtn').disabled = false; $('writeBtn').click(); }""")
    pg.wait_for_function("asked.includes('failed')")
    pg.wait_for_function("asked.lastIndexOf('/check') > asked.indexOf('failed')")
    c.idle()
    asked = pg.evaluate("asked")
    expect("the check came after the write", "/check" not in asked[asked.index("/save"):asked.index("failed")], asked)
    expect("message stays", c.text("#msg") == "没有写成", c.text("#msg"))
    expect("the words are kept", pg.input_value("#newtext") == "鱼豆" and [o.text for o in c.session().ops] == ["鱼豆"])


def late_state(c):
    """An answer about the file from before a change does not bring 已保存 back over it."""
    c.start(c.copy())
    c.edit()
    c.command("save")
    c.page.wait_for_selector("#revealBtn", state="visible")
    c.page.evaluate("""() => { const real = api; window.lit = 0;
        api = async (m, u, b) => { const r = await real(m, u, b);
            if (u.startsWith('/state/')) { api = real; window.held = true; await new Promise(f => { window.release = f; }); }
            return r; };
        updateState(); }""")
    c.page.wait_for_function("window.held")
    c.page.evaluate("setEdits({ edits: 2, unsaved: true })")          # what the answer to a new edit does
    c.page.evaluate("async () => { release(); await stateNow; }")
    expect("not lit by the old answer", not c.visible("#result") and c.page.is_enabled("#saveBtn"))


CASES = [
    ("1 home with nothing yet", home_empty, {}),
    ("2 open from home, dialog cancelled and used", open_from_home, {}),
    ("3 edit and find together, other modes below", tabs_apart, {}),
    ("4 recent files, one of them deleted", recents, {}),
    ("5 leave without changes", leave_clean, {}),
    ("6 leave: cancel and Esc keep everything", leave_cancel, {}),
    ("7 leave: do not save", leave_discard, {}),
    ("8 leave: save", leave_save, {}),
    ("9 leave: save, file exists, cancelled", leave_save_exists, {}),
    ("10 leave: save fails its check", leave_save_fails_check, {}),
    ("11 leave with text typed but not written", leave_typed, {}),
    ("12 leave with typed text that does not fit", leave_typed_too_wide, {}),
    ("13 open another file over unsaved changes", open_other, {}),
    ("14 a used or bad token", bad_token, {}),
    ("15 crash, resume, save", crash_resume, {}),
    ("16 crash, discard", crash_discard, {}),
    ("17 crash, the original changed since", crash_original_changed, {}),
    ("18 crash, the same file opened again", crash_open_same, {}),
    ("19 page loaded again keeps the open file", reload_keeps, {}),
    ("20 save, show in Finder", save_and_reveal, {}),
    ("21 save writes typed text", save_typed, {}),
    ("22 undo: typing first, then the edit", undo_two_kinds, {}),
    ("23 Enter while composing", composing, {}),
    ("24 find command, replace, undo the batch", find_command, {}),
    ("25 zoom", zoom, {"device_scale_factor": 2}),
    ("26 drafts cannot be written", draft_fail, {}),
    ("27 a dropped file that is not a PDF", drop_other, {}),
    ("28 commands with nothing open", nothing_open, {}),
    ("29 900 px wide", narrow, {"viewport": {"width": 900, "height": 600}}),
    ("30 dark mode", dark, {"color_scheme": "dark"}),
    ("31 two actions at once leave no button grey", overlapping, {}),
    ("32 no technical words on any screen", plain_words, {}),
    ("33 saved file replaced, then closing asks", replaced_then_leave, {}),
    ("34 saved file replaced, back to the window", replaced_then_back, {}),
    ("35 closing while the state is being asked", leave_waits_for_newest, {}),
    ("36 state not answered counts as unsaved", state_unanswered, {}),
    ("37 saved file replaced or deleted, then only paging", replaced_then_page, {}),
    ("38 saved file replaced while saving", replaced_during_save, {}),
    ("39 leave: save, but the file is replaced at once", leave_save_replaced, {}),
    ("40 leave without changes, saved file replaced at once", leave_clean_replaced, {}),
    ("41 typing and clicking while saving", type_while_saving, {}),
    ("42 save in the middle of a pinyin word", composing_while_saving, {}),
    ("43 typing after a save hides 已保存", typed_after_save, {}),
    ("44 clicking elsewhere while a write waits for its image", leave_tab_while_writing, {}),
    ("45 every way in during a write is shut", nothing_gets_in, {}),
    ("46 the lock opens after errors, missing pictures, quick paging", lock_opens, {}),
    ("47 a check due during a failed write leaves its message", typed_just_before, {}),
    ("48 a late state answer does not light 已保存", late_state, {}),
    ("49 save in the middle of a pinyin word, then a tab at once", composing_then_tab, {}),
    ("50 typed again after a preview and saved at once", changed_after_preview, {}),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default=None)
    ap.add_argument("--shots", type=Path, default=None)
    ap.add_argument("--only", default="", help="case numbers, e.g. 5,6")
    a = ap.parse_args()
    if a.shots:
        a.shots.mkdir(parents=True, exist_ok=True)
    only = {n for n in a.only.split(",") if n}
    ok, why = synth.font_ok()
    if not ok:
        sys.exit(f"synthetic PDFs cannot be made: {why}")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        fonts = synth.font_dir(tmp)
        src = {k: synth.make(tmp, k) for k in ("table", "form")}
        with mock.patch.dict(os.environ, {"PDF_REWRITE_FONT_DIRS": str(fonts)}), \
             mock.patch.object(server, "FONT_CHECKLIST", []), \
             mock.patch.object(server, "data_dir", None), mock.patch.object(server, "_reveal", None), \
             serve() as port, sync_playwright() as pw:
            server._font_index = LocalFontIndex([str(fonts)])
            browser = pw.chromium.launch(channel=a.channel)
            for name, fn, ctx in CASES:
                if only and name.split()[0] not in only:
                    continue
                c = None
                try:
                    c = Case(browser, port, src, tmp, a.shots, **ctx)
                    fn(c)
                    step(name, not c.errors, "; ".join(c.errors))
                except Exception as ex:
                    at = [f.lineno for f in traceback.extract_tb(ex.__traceback__) if f.filename == __file__]
                    step(name, False, f"lines {at}: {type(ex).__name__}: {(str(ex).splitlines() or [''])[0]}"
                         + (f" | page errors: {c.errors}" if c and c.errors else ""))
                finally:
                    if c:
                        c.end()
            browser.close()
    oks = [ok for _, ok, _ in origin_accept.results]
    print(f"{sum(oks)}/{len(oks)} passed")
    sys.exit(0 if oks and all(oks) else 1)


if __name__ == "__main__":
    main()
