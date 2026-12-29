"""Drive the app's real Mac window from inside its own process (macOS only).

The real app.main(), window.py, menus, WKWebView and page run; this file only posts
key events into the app's own queue, clicks page elements and reads results. It does
not touch the user's keyboard, mouse or clipboard, and works with the screen locked.
It is not a replacement for a person at the real keyboard (input methods, Finder drags).

    .venv/bin/python tests/window_mac_drive.py PDF OUTDIR

PDF must be a synthetic file with a date in its first page. Each session is a separate
process, on port 7830 up, with its own data and log folders under OUTDIR. Exit 1 on failure.
"""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLE = "local.pdf-rewrite.drive"             # own preferences, not the real app's
FRAME = ((140.0, 150.0), (1010.0, 700.0))
CMD, SHIFT = 1 << 20, 1 << 17
CODES = {"2": 19, "0": 29, "7": 26, "z": 6, "f": 3, "w": 13, "q": 12, "s": 1, "o": 31,
         "=": 24, "-": 27, "\x1b": 53, "\r": 36}


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


# ------------------------------------------------------------- one session

def session(name, out):
    sys.path.insert(0, str(ROOT))
    from Foundation import NSBundle, NSMakeRange, NSNotFound, NSRunLoop, NSRunLoopCommonModes, NSTimer
    NSBundle.mainBundle().infoDictionary()["CFBundleIdentifier"] = BUNDLE
    import objc
    from AppKit import (NSURL, NSApplication, NSBitmapImageRep, NSEvent, NSObject, NSPasteboard)
    from pdf_rewrite import app, window

    results = out / "results.jsonl"
    pdf = out / "pdf"

    def note(ok, what, **kw):
        with open(results, "a", encoding="utf-8") as f:
            f.write(json.dumps({"session": name, "ok": ok, "what": what, **kw}, ensure_ascii=False) + "\n")

    def check(what, ok, **kw):
        note(bool(ok), what, **kw)

    class FakeDrag(NSObject):
        def draggingPasteboard(self):
            return self.pb

    d = lambda: window._delegate                       # noqa: E731
    nsapp = NSApplication.sharedApplication()

    def key(ch, mods=0):
        for kind in (10, 11):                          # key down, key up
            e = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
                kind, (0, 0), mods, time.time(), d().win.windowNumber(), None, ch, ch, False, CODES[ch])
            nsapp.postEvent_atStart_(e, False)

    def close_key():
        """⌘W. Its menu item goes to the key window; with the screen locked there is none,
        so the same performClose: is sent straight to the window and the key is noted as not tested."""
        if d().win.isKeyWindow():
            key("w", CMD)
            note(True, "⌘W 按键送到窗口")
        else:
            note(None, "没测：⌘W 按键本身（窗口拿不到键盘焦点），改为直接发同一个关窗动作",
                 key_window=str(nsapp.keyWindow()), active=bool(nsapp.isActive()))
            d().win.performClose_(None)

    # Steps are generators: yield seconds to wait, or ("js", code) for a value,
    # or ("until", code, seconds) for a page condition, or ("shot", file).
    def edit(old="2026", new="2027"):
        yield ("until", "st.runs.length > 0 && running === 0", 20)
        yield ("js", f"document.querySelectorAll('.run')[st.runs.findIndex(r => r.text.includes('{old}'))].click(); 1")
        yield 0.5
        yield ("js", f"$('newtext').value = $('newtext').value.replace('{old}', '{new}');"
                     "$('newtext').dispatchEvent(new Event('input', {bubbles: true})); 1")
        ok = yield ("until", "!$('writeBtn').disabled", 20)
        check("改字后可以预览", ok)
        yield ("js", "$('previewBtn').click(); 1")            # 写入 would save at once
        ok = yield ("until", "running === 0 && st.edits > 0 && isDirty()", 30)
        check("预览后算没保存", ok)
        off = yield ("js", "['homeBtn', 'pickBtn', 'undoBtn', 'saveBtn'].filter(i => $(i).disabled).join()")
        check("按钮没有卡在灰色", not off, grey=off)
        yield 0.5

    def drop(path):
        pb = NSPasteboard.pasteboardWithUniqueName()
        pb.clearContents()
        pb.writeObjects_([NSURL.fileURLWithPath_(str(path))])
        f = FakeDrag.alloc().init()
        f.pb = pb
        return d().web.draggingEntered_(f), d().web.performDragOperation_(f)

    def main_flow():
        a = pdf / "合成报价单.pdf"
        before = sha(a)
        ok = yield ("until", "!$('home').hidden", 20)
        check("启动后是首页", ok)
        yield ("shot", "01-首页.png")
        entered, done = drop(a)
        ok = yield ("until", "!!st.doc && running === 0", 30)
        check("窗口收到拖进来的 PDF 并打开（系统拖放接口，不是访达里真拖）", ok and entered and done)
        check("标题是文件名", d().win.title() == a.name, title=d().win.title())
        yield ("shot", "02-打开.png")

        # typing and Chinese composition in the text box
        yield ("js", "document.querySelectorAll('.run')[st.runs.findIndex(r => r.text.includes('2026'))].click(); 1")
        yield 0.5
        d().win.makeFirstResponder_(d().web)
        yield ("js", "$('newtext').focus(); $('newtext').select(); 1")
        for ch in "2027":
            key(ch)
        yield 1
        v = yield ("js", "$('newtext').value")
        check("按键能打进输入框", v == "2027", value=v)
        for t in ("n", "ni", "ni h", "ni hao"):
            d().web.setMarkedText_selectedRange_replacementRange_(t, NSMakeRange(len(t), 0), (NSNotFound, 0))
        yield 0.5
        d().web.insertText_replacementRange_("你好", (NSNotFound, 0))
        yield 0.5
        v = yield ("js", "$('newtext').value")
        check("中文组字、上屏（输入法接口，不是真键盘拼音）", v == "2027你好", value=v)
        key("z", CMD)
        yield 0.7
        v2 = yield ("js", "[$('newtext').value, st.edits]")
        check("在输入框里 ⌘Z 只退输入", list(v2)[0] != v and list(v2)[1] == 0, value=str(v2))
        yield ("js", "$('newtext').value = st.sel.text; $('newtext').dispatchEvent(new Event('input')); 1")

        yield from edit()
        check("改字后标记未保存", d().win.isDocumentEdited())
        yield ("shot", "03-改字.png")
        yield ("js", "document.activeElement.blur(); 1")
        key("z", CMD)
        ok = yield ("until", "st.edits === 0 && running === 0", 20)
        check("⌘Z 撤回改字", ok and not d().win.isDocumentEdited())

        z0 = yield ("js", "SCALE")
        key("=", CMD)
        yield 1
        z1 = yield ("js", "SCALE")
        key("-", CMD)
        key("-", CMD)
        yield 1
        z2 = yield ("js", "SCALE")
        key("0", CMD)
        yield 1
        z3 = yield ("js", "SCALE")
        check("⌘+ ⌘- ⌘0 缩放", z1 > z0 > z2 and z3 == z0, values=[z0, z1, z2, z3])
        key("f", CMD)
        yield 1
        v = yield ("js", "document.activeElement.id")
        check("⌘F 到查找框", v == "findQ", focus=v)
        note(None, "没测：剪切、复制、粘贴（会动到用户的剪贴板）")
        key("o", CMD)
        yield 2
        sheet = d().win.attachedSheet()
        check("⌘O 弹出系统选文件框", sheet is not None, cls=sheet.className() if sheet else None)
        if sheet:
            d().win.endSheet_returnCode_(sheet, 0)
        yield 1
        v = yield ("js", "!!st.doc && running === 0")
        check("选文件点取消，文件还开着", v)

        # unsaved changes: close, quit
        yield ("js", "document.querySelector('#tabs [data-mode=replace]').click(); 1")
        yield 0.5
        yield from edit()
        close_key()
        ok = yield ("until", "$('leaveDlg').open", 10)
        check("关窗：有没保存的修改会问", ok and d().win.isVisible())
        yield ("shot", "04-没保存提醒.png")
        yield ("js", "$('leaveCancel').click(); 1")
        yield 1
        v = yield ("js", "st.edits")
        check("点取消，窗口和修改都在", d().win.isVisible() and v == 1, edits=v)
        key("q", CMD)
        ok = yield ("until", "$('leaveDlg').open", 10)
        check("⌘Q 有没保存的修改会问", ok)
        yield ("js", "$('leaveCancel').click(); 1")
        yield 2
        check("退出点取消，软件还在", d().controller._asking is None and d().win.isVisible())
        key("s", CMD)
        ok = yield ("until", "!!st.savedPath && !isDirty() && running === 0", 60)
        saved = yield ("js", "st.savedPath")
        check("⌘S 存成新文件", ok and saved and Path(saved).exists() and Path(saved) != a, path=str(saved))
        check("保存后草稿清掉", not list((out / "data" / "drafts").glob("*.json")))
        check("原件没变", sha(a) == before)
        yield ("shot", "05-保存后.png")
        close_key()
        yield 2.5
        check("关窗：没有未保存时直接关", not d().win.isVisible())
        d().applicationShouldHandleReopen_hasVisibleWindows_(None, False)
        yield 1
        v = yield ("js", "!$('home').hidden && document.querySelectorAll('.recent').length")
        check("点程序坞图标回到首页，有最近文件", d().win.isVisible() and v == 1, recents=v)
        yield ("shot", "06-首页有最近文件.png")

        # do not save
        yield ("js", "document.querySelector('.recent').click(); 1")
        yield ("until", "!!st.doc && running === 0", 30)
        yield from edit()
        check("没保存时草稿在本机", len(list((out / "data" / "drafts").glob("*.json"))) == 1)
        close_key()
        yield ("until", "$('leaveDlg').open", 10)
        yield ("js", "$('leaveDiscard').click(); 1")
        yield 2.5
        check("选不保存：关窗、草稿清掉",
              not d().win.isVisible() and not list((out / "data" / "drafts").glob("*.json")))
        d().show_window()
        yield 1

        # full screen, then close
        d().win.toggleFullScreen_(None)
        yield 4
        full = bool(d().win.styleMask() & (1 << 14))
        note(None if not full else True, "进入全屏" if full else "没测：锁屏时进不了全屏")
        if full:
            close_key()
            yield 5
            check("全屏时关窗：先退全屏再关",
                  not d().win.isVisible() and not d().win.styleMask() & (1 << 14))
            d().show_window()
            yield 1

        # remembered position, then a crash with unsaved work
        d().win.setFrame_display_(FRAME, True)
        yield 1
        d().open_path(str(a))
        yield ("until", "!!st.doc && running === 0", 30)
        yield from edit()
        yield 1
        note(True, "强制结束（kill -9）")
        os.kill(os.getpid(), signal.SIGKILL)

    def resume_flow():
        a = pdf / "合成报价单.pdf"
        f = d().win.frame()
        got = ((f.origin.x, f.origin.y), (f.size.width, f.size.height))
        check("重开后窗口位置和大小跟上次一样", got == FRAME, got=str(got))
        ok = yield ("until", "!$('homeDrafts').hidden", 20)
        check("意外退出后首页提示接着改", ok)
        yield ("shot", "07-意外退出后重开.png")
        yield ("js", "document.querySelector('.resume').click(); 1")
        yield ("until", "!!st.doc && running === 0", 30)
        v = yield ("js", "[st.edits, st.runs.some(r => r.text.includes('2027'))]")
        check("接着改：修改都回来了", list(v) == [1, True], value=str(v))
        yield ("shot", "08-接着改.png")
        key("q", CMD)
        ok = yield ("until", "$('leaveDlg').open", 10)
        check("恢复后退出也会问", ok)
        # the earlier _edited.pdf is there, so 「保存」 asks about it: choose 不保存 instead
        note(sha(a) == json.loads((out / "orig.json").read_text()), "原件没变")
        yield ("js", "$('leaveDiscard').click(); 1")
        yield 10
        check("选不保存后应该已经退出", False)

    def save_quit_flow():
        d().open_path(str(pdf / "第二份.pdf"))
        yield ("until", "!!st.doc && running === 0", 30)
        yield from edit()
        key("q", CMD)
        yield ("until", "$('leaveDlg').open", 10)
        yield ("js", "$('leaveSave').click(); 1")
        yield 30
        check("选保存后应该已经退出", False)

    def replaced_flow():
        d().open_path(str(pdf / "第四份.pdf"))
        yield ("until", "!!st.doc && running === 0", 30)
        yield from edit()
        key("s", CMD)
        ok = yield ("until", "!!st.savedPath && !isDirty() && running === 0", 60)
        check("存好后标题没有未保存标记", ok and not d().win.isDocumentEdited())
        saved = Path((yield ("js", "st.savedPath")))
        other = saved.with_suffix(".tmp")                      # another program puts its own file there
        shutil.copyfile(pdf / "第四份.pdf", other)
        os.replace(other, saved)
        key("q", CMD)
        ok = yield ("until", "$('leaveDlg').open", 10)
        check("保存的文件被换掉后 ⌘Q 会问", ok and d().win.isVisible())
        check("保存的文件被换掉后标题标记未保存", d().win.isDocumentEdited())
        yield ("shot", "09-保存的文件被换掉后退出.png")
        yield ("js", "$('leaveDiscard').click(); 1")
        yield 10
        check("选不保存后应该已经退出", False)

    def sigterm_flow():
        d().open_path(str(pdf / "第三份.pdf"))
        yield ("until", "!!st.doc && running === 0", 30)
        yield from edit()
        os.kill(os.getpid(), signal.SIGTERM)
        yield 10
        check("收到结束信号后应该已经退出", False)

    flow = {"main": main_flow, "resume": resume_flow, "save-quit": save_quit_flow,
            "replaced": replaced_flow, "sigterm": sigterm_flow}[name]

    class Driver(NSObject):
        def init(self):
            self = objc.super(Driver, self).init()
            self.gen, self.wake, self.busy, self.value, self.until = None, 0, False, None, None
            return self

        @objc.python_method
        def js(self, code, then):
            self.busy = True

            def done(r, e):
                self.busy = False
                if e is not None:
                    note(False, "页面脚本出错", code=code[:120], error=str(e)[:300])
                then(r)
            d().web.evaluateJavaScript_completionHandler_(code, done)

        @objc.python_method
        def set(self, v):
            self.value = v

        def tick_(self, _t):
            if self.busy or time.time() < self.wake or not (d() and d().controller and d().controller.ready):
                return
            if self.until:
                code, end = self.until

                def got(r):
                    if r or time.time() > end:
                        self.until, self.value = None, bool(r)
                self.js(f"!!({code})", got)
                return
            if self.gen is None:
                self.gen, self.value = flow(), None
            value, self.value = self.value, None
            try:
                step = self.gen.send(value)
            except StopIteration:
                os._exit(0)
            except Exception as ex:
                note(False, "驱动脚本出错", error=repr(ex))
                os._exit(3)
            if isinstance(step, (int, float)):
                self.wake = time.time() + step
            elif step[0] == "js":
                self.js(step[1], self.set)
            elif step[0] == "until":
                self.until = (step[1], time.time() + step[2])
            elif step[0] == "shot":
                self.shot(step[1])

        @objc.python_method
        def shot(self, file):
            self.busy = True

            def done(img, err):
                self.busy = False
                if img is None:
                    note(False, f"截图 {file}", error=str(err))
                    return
                rep = NSBitmapImageRep.imageRepWithData_(img.TIFFRepresentation())
                rep.representationUsingType_properties_(4, {}).writeToFile_atomically_(
                    str(out / "shots" / file), True)
            d().web.takeSnapshotWithConfiguration_completionHandler_(None, done)

    driver = Driver.alloc().init()
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(0.1, driver, "tick:", None, True)
    # common modes: the quit prompt runs the loop in the modal mode
    NSRunLoop.mainRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
    app.main()


# --------------------------------------------------------------- all sessions

def main():
    src, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    if out.exists():
        sys.exit(f"{out} exists")
    for sub in ("pdf", "shots", "data", "log"):
        (out / sub).mkdir(parents=True)
    for n in ("合成报价单", "第二份", "第三份", "第四份"):
        shutil.copyfile(src, out / "pdf" / f"{n}.pdf")
    (out / "orig.json").write_text(json.dumps(sha(src)))
    subprocess.run(["defaults", "delete", BUNDLE], capture_output=True)
    env = {**os.environ, "PDF_REWRITE_PORT": "7830", "PDF_REWRITE_DATA_DIR": str(out / "data"),
           "PDF_REWRITE_LOG_DIR": str(out / "log"), "PYTHONDONTWRITEBYTECODE": "1"}
    results = out / "results.jsonl"

    def add(what, ok, **kw):
        with open(results, "a", encoding="utf-8") as f:
            f.write(json.dumps({"session": "outside", "ok": bool(ok), "what": what, **kw}, ensure_ascii=False) + "\n")

    drafts = lambda: list((out / "data" / "drafts").glob("*.json"))                    # noqa: E731
    try:
        for name, want in (("main", -9), ("resume", 0), ("save-quit", 0), ("replaced", 0), ("sigterm", 0)):
            t0 = time.time()
            with open(out / "log" / f"{name}.out", "w") as f:
                try:
                    rc = subprocess.run([sys.executable, __file__, "--session", name, str(out)],
                                        env=env, stdout=f, stderr=f, timeout=240).returncode
                except subprocess.TimeoutExpired:
                    rc = "timeout"
            add(f"{name}：按预期结束", rc == want, rc=rc, seconds=round(time.time() - t0, 1))
            log = (out / "log" / "server.log").read_text(encoding="utf-8")
            if name == "main":
                add("强制结束后草稿还在", len(drafts()) == 1)
                continue
            add(f"{name}：端口释放", log.rstrip().endswith("released"))
            if name == "resume":
                add("退出选不保存：草稿清掉", not drafts())
            if name == "save-quit":
                add("退出选保存：新文件写好、草稿清掉",
                    (out / "pdf" / "第二份_edited.pdf").exists() and not drafts())
            if name == "replaced":
                add("文件被换掉后退出选不保存：别人的文件没动、草稿清掉",
                    sha(out / "pdf" / "第四份_edited.pdf") == sha(src) and not drafts())
            if name == "sigterm":
                add("被系统结束：草稿留着", len(drafts()) == 1)
        for n in ("合成报价单", "第二份", "第三份", "第四份"):
            add(f"原件没变：{n}", sha(out / "pdf" / f"{n}.pdf") == sha(src))
    finally:
        subprocess.run(["defaults", "delete", BUNDLE], capture_output=True)
    rows = [json.loads(x) for x in results.read_text(encoding="utf-8").splitlines()]
    for r in rows:
        extra = {k: v for k, v in r.items() if k not in ("session", "ok", "what")}
        print({True: "PASS", False: "FAIL", None: "SKIP"}[r["ok"]], f"[{r['session']}]", r["what"], extra or "")
    bad = sum(r["ok"] is False for r in rows)
    print(f"{sum(r['ok'] is True for r in rows)} passed, {bad} failed, {sum(r['ok'] is None for r in rows)} not tested")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    if sys.argv[1] == "--session":
        session(sys.argv[2], Path(sys.argv[3]))
    else:
        main()
