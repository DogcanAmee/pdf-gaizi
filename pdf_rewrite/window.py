"""The app's own Mac window (PyObjC / AppKit / WebKit).

One NSWindow with a WKWebView showing the local page.  Page decisions live in
controller.py; this module is the AppKit shell: window, menus, Dock, file
panels, JS bridge, navigation policy and dragging.  It is imported only from
app.main() so Linux can import pdf_rewrite.app without PyObjC.
"""
from __future__ import annotations

import json
import logging
import threading

import objc
from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication,
                    NSApplicationActivationPolicyRegular, NSBackingStoreBuffered,
                    NSDragOperationCopy, NSMenu, NSMenuItem, NSModalResponseOK,
                    NSObject, NSOpenPanel, NSPasteboardURLReadingFileURLsOnlyKey,
                    NSURL, NSWindow, NSWorkspace)
from Foundation import NSTimer, NSURLRequest
from PyObjCTools import AppHelper
from WebKit import (WKContentWorld, WKWebView, WKWebViewConfiguration)

from . import server
from .controller import Controller

log = logging.getLogger("pdf_rewrite.window")

APP_NAME = "PDF改字"
INITIAL_SIZE = (1280, 860)
MIN_SIZE = (900, 600)
FRAME_AUTOSAVE = "PDFRewriteMainWindow"

NSWindowStyleMaskTitled = 1
NSWindowStyleMaskClosable = 2
NSWindowStyleMaskMiniaturizable = 4
NSWindowStyleMaskResizable = 8
NSCommandKeyMask = 1 << 20
NSShiftKeyMask = 1 << 17
NSAlternateKeyMask = 1 << 19
NSControlKeyMask = 1 << 18
WKNavigationActionPolicyCancel = 0
WKNavigationActionPolicyAllow = 1
NSTerminateNow = 1
NSTerminateLater = 2
NSTerminateCancel = 3

# Menu actions implemented by the delegate (the rest go to the responder chain).
CUSTOM_ACTIONS = {
    "openDoc:", "saveDoc:", "revealDoc:", "undoEdit:", "redoEdit:",
    "findText:", "zoomIn:", "zoomOut:", "zoomReset:", "showLog:",
}

_delegate = None


# -------------------------------------------------------------- main thread

def _main(fn):
    """Run fn on the main thread and wait for its result (not from main itself)."""
    if threading.current_thread() is threading.main_thread():
        return fn()
    done = threading.Event()
    box = []

    def run():
        try:
            box.append((True, fn()))
        except BaseException as ex:                # carry it back to the caller
            box.append((False, ex))
        finally:
            done.set()

    AppHelper.callAfter(run)
    done.wait()
    ok, value = box[0]
    if ok:
        return value
    raise value


def _utis(types):
    """server.pick_file's types are AppleScript lists: '{"com.adobe.pdf"}'."""
    out = []
    for part in str(types).strip().strip("{}").split(","):
        uti = part.strip().strip('"')
        if uti:
            out.append(uti)
    return out


def file_picker(types, prompt):
    """Called by server.pick_file on the server thread: show a native open panel.

    The panel is created and run on the main thread.  The server thread waits
    for the answer; the main thread never waits on the server thread.
    """
    utis = _utis(types)
    prompt = str(prompt or "")
    box = {"event": threading.Event(), "path": None, "panel": None}

    def panel():
        p = NSOpenPanel.openPanel()
        p.setCanChooseFiles_(True)
        p.setCanChooseDirectories_(False)
        p.setAllowsMultipleSelection_(False)
        p.setPrompt_("打开")
        p.setMessage_(prompt)
        if utis:
            p.setAllowedFileTypes_(utis)
        box["panel"] = p

        def finished(resp):
            url = p.URL() if resp == NSModalResponseOK else None
            box["path"] = url.path() if url is not None else None
            box["event"].set()

        win = _delegate.win if _delegate is not None else None
        if win is not None:
            p.beginSheetModalForWindow_completionHandler_(win, finished)
        else:
            p.beginWithCompletionHandler_(finished)

    if threading.current_thread() is threading.main_thread():
        # Defensive only: /pick runs on the server thread.  Never deadlock on
        # the main thread if a future caller gets this wrong.
        raise RuntimeError("file_picker called on the main thread")
    _main(panel)
    box["event"].wait()
    return box["path"]


# ------------------------------------------------------------------- dragging

def _pdf_urls(info):
    """PDF file paths being dragged, or [] (page-internal drags have none)."""
    urls = info.draggingPasteboard().readObjectsForClasses_options_(
        [NSURL], {NSPasteboardURLReadingFileURLsOnlyKey: True}) or []
    return [u.path() for u in urls if u.path() and u.path().lower().endswith(".pdf")]


class DropWebView(WKWebView):
    """Accept dragged PDF files; leave everything else (thumbnail reordering) to WebKit."""

    def draggingEntered_(self, info):
        if _pdf_urls(info):
            return NSDragOperationCopy
        return objc.super(DropWebView, self).draggingEntered_(info)

    def draggingUpdated_(self, info):
        if _pdf_urls(info):
            return NSDragOperationCopy
        return objc.super(DropWebView, self).draggingUpdated_(info)

    def prepareForDragOperation_(self, info):
        if _pdf_urls(info):
            return True
        return objc.super(DropWebView, self).prepareForDragOperation_(info)

    def performDragOperation_(self, info):
        paths = _pdf_urls(info)
        if not paths:
            return objc.super(DropWebView, self).performDragOperation_(info)
        app = NSApplication.sharedApplication().delegate()
        if app is not None:
            app.openPath_(paths[0])
        return True


# ---------------------------------------------------------------------- bridge

class Bridge(NSObject):
    """WKScriptMessageHandler: the page posts JSON strings before we trust them."""

    def userContentController_didReceiveScriptMessage_(self, _controller, msg):
        try:
            frame = msg.frameInfo()
            main_frame = bool(frame.isMainFrame()) if frame is not None else False
            url = frame.request().URL() if frame is not None else None
            if url is None:
                scheme, host, port = "", "", 0
            else:
                scheme = url.scheme() or ""
                host = url.host() or ""
                number = url.port()
                port = (int(number) if number is not None
                        else 443 if scheme == "https" else 80)
            if _delegate is None or _delegate.controller is None:
                return
            if not _delegate.controller.trusted(main_frame, scheme, host, port):
                log.warning("ignored a page message from an untrusted frame")
                return
            body = msg.body()
            if not isinstance(body, str):
                return
            message = json.loads(body)
        except Exception as ex:
            log.warning("ignored malformed page message: %s", ex)
            return
        _delegate.controller.on_message(message)


class View:
    """The controller's view, implemented by the delegate and its web view."""

    def __init__(self, delegate):
        self.d = delegate

    def load(self, path):
        self.d.load_(path)

    def call(self, fn, args, done):
        self.d.call_js(fn, args, done)

    def show(self):
        self.d.show_window()

    def hide(self):
        self.d.hide_window()

    def set_state(self, name, dirty, doc, can_undo, saved):
        self.d.apply_state(name, dirty, doc, can_undo, saved)

    def reply_quit(self, yes):
        self.d.reply_quit(yes)


# ------------------------------------------------------------------ delegate

class Delegate(NSObject):
    def init(self):
        self = objc.super(Delegate, self).init()
        if self is None:
            return None
        self.srv = None
        self.thread = None
        self.port = 0
        self.web = None
        self.win = None
        self.pending = None
        self.controller = None
        self.terminating = False
        self.hiding_for_fullscreen = False
        return self

    # ------------------------------------------------------------ app lifecycle
    def applicationWillFinishLaunching_(self, _notification):
        self.menu()

    def applicationDidFinishLaunching_(self, _notification):
        conf = WKWebViewConfiguration.alloc().init()
        ucc = conf.userContentController()
        self.bridge = Bridge.alloc().init()      # the content controller does not retain it
        ucc.addScriptMessageHandler_name_(self.bridge, "pdfapp")
        self.web = DropWebView.alloc().initWithFrame_configuration_(
            ((0, 0), INITIAL_SIZE), conf)
        self.web.setUIDelegate_(self)
        self.web.setNavigationDelegate_(self)

        style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
                 | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable)
        self.win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), INITIAL_SIZE), style, NSBackingStoreBuffered, False)
        self.win.setReleasedWhenClosed_(False)
        self.win.setMinSize_(MIN_SIZE)
        self.win.center()
        # setFrameAutosaveName_ restores a saved frame; with none it stays centred.
        self.win.setFrameAutosaveName_(FRAME_AUTOSAVE)
        self.win.setDelegate_(self)
        self.win.setContentView_(self.web)
        self.win.makeKeyAndOrderFront_(None)

        self.controller = Controller(View(self), server.issue_open_token,
                                     f"http://127.0.0.1:{self.port}")
        self.apply_state("", False, False, False, False)
        self.load_("/")
        if self.pending:
            path, self.pending = self.pending, None
            self.controller.open_path(path)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, visible):
        if self.controller is not None:
            self.controller.reopen()
        return True

    def applicationShouldTerminate_(self, _app):
        if self.terminating:
            return NSTerminateNow
        if self.controller is None:
            return NSTerminateNow
        answer = self.controller.quit_requested()
        return {"now": NSTerminateNow, "later": NSTerminateLater,
                "cancel": NSTerminateCancel}[answer]

    def applicationWillTerminate_(self, _notification):
        if self.srv is not None:
            from . import app as app_module
            app_module._shutdown(self.srv, self.thread, self.port, "system")

    def application_openURLs_(self, _app, urls):
        paths = [u.path() for u in urls if u.path()]
        if not paths:
            return
        if self.controller is None or self.win is None:
            self.pending = paths[0]         # Finder may beat the window; first wins
            return
        self.controller.open_path(paths[0])

    def tick_(self, _timer):
        from . import app as app_module
        if app_module.take_sigterm():
            self.terminating = True
            if self.srv is not None:
                app_module._shutdown(self.srv, self.thread, self.port, "signal")
            AppHelper.stopEventLoop()

    # ------------------------------------------------------------------- menu
    @objc.python_method
    def menu(self):
        bar = NSMenu.alloc().init()

        def add(title, items):
            top = NSMenuItem.alloc().init()
            sub = NSMenu.alloc().initWithTitle_(title)
            sub.setAutoenablesItems_(False)             # apply_state controls greying
            for spec in items:
                if spec is None:
                    sub.addItem_(NSMenuItem.separatorItem())
                    continue
                name, action, key = spec[:3]
                mods = spec[3] if len(spec) > 3 else NSCommandKeyMask
                item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    name, action, key)
                item.setKeyEquivalentModifierMask_(mods)
                if action in CUSTOM_ACTIONS:
                    item.setTarget_(self)
                sub.addItem_(item)
            top.setSubmenu_(sub)
            bar.addItem_(top)
            return sub

        add(APP_NAME, [
            (f"关于 {APP_NAME}", "orderFrontStandardAboutPanel:", "", 0),
            None,
            (f"隐藏 {APP_NAME}", "hide:", "h", NSCommandKeyMask),
            ("隐藏其他", "hideOtherApplications:", "h",
             NSAlternateKeyMask | NSCommandKeyMask),
            None,
            (f"退出 {APP_NAME}", "terminate:", "q", NSCommandKeyMask),
        ])

        self.file_menu = add("文件", [
            ("打开…", "openDoc:", "o"),
            ("保存", "saveDoc:", "s"),
            ("在访达中显示", "revealDoc:", "", 0),
            None,
            ("关闭窗口", "performClose:", "w"),
        ])
        edit_menu = add("编辑", [
            ("撤销", "undoEdit:", "z"),
            ("重做", "redoEdit:", "z", NSShiftKeyMask | NSCommandKeyMask),
            None,
            ("剪切", "cut:", "x"),
            ("拷贝", "copy:", "c"),
            ("粘贴", "paste:", "v"),
            ("全选", "selectAll:", "a"),
            None,
            ("查找…", "findText:", "f"),
        ])
        self.view_menu = add("显示", [
            ("放大", "zoomIn:", "+"),
            ("缩小", "zoomOut:", "-"),
            ("实际大小", "zoomReset:", "0"),
            None,
            ("进入全屏幕", "toggleFullScreen:", "f",
             NSControlKeyMask | NSCommandKeyMask),
        ])
        add("窗口", [("最小化", "miniaturize:", "m")])
        add("帮助", [("打开日志", "showLog:", "", 0)])

        NSApplication.sharedApplication().setMainMenu_(bar)
        self.menu_items = {
            "save": self.file_menu.itemAtIndex_(1),
            "reveal": self.file_menu.itemAtIndex_(2),
            "undo": edit_menu.itemAtIndex_(0),
            "redo": edit_menu.itemAtIndex_(1),
            "find": edit_menu.itemAtIndex_(8),
            "zoomIn": self.view_menu.itemAtIndex_(0),
            "zoomOut": self.view_menu.itemAtIndex_(1),
            "zoomReset": self.view_menu.itemAtIndex_(2),
        }
        # ⌘= also zooms in: same physical key as ⌘+ on a US keyboard.
        eq = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "放大", "zoomIn:", "=")
        eq.setKeyEquivalentModifierMask_(NSCommandKeyMask)
        eq.setTarget_(self)
        eq.setHidden_(True)                     # only the ⌘= shortcut, not a second row
        eq.setAllowsKeyEquivalentWhenHidden_(True)
        self.view_menu.insertItem_atIndex_(eq, 1)
        self.menu_items["zoomInEq"] = eq

    # ------------------------------------------------------------------ window
    @objc.python_method
    def show_window(self):
        if self.win is None:
            return
        self.hiding_for_fullscreen = False       # a show during exit-fullscreen wins
        self.win.makeKeyAndOrderFront_(None)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

    @objc.python_method
    def hide_window(self):
        if self.win is None:
            return
        if self.win.styleMask() & (1 << 14):     # full screen: leaving it first
            self.hiding_for_fullscreen = True
            self.win.toggleFullScreen_(None)
            return
        self.hiding_for_fullscreen = False
        self.win.orderOut_(None)

    def windowDidExitFullScreen_(self, _notification):
        if self.hiding_for_fullscreen:
            self.hiding_for_fullscreen = False
            self.win.orderOut_(None)

    @objc.python_method
    def load_(self, path):
        url = NSURL.URLWithString_(f"http://127.0.0.1:{self.port}{path}")
        self.web.loadRequest_(NSURLRequest.requestWithURL_(url))

    @objc.python_method
    def call_js(self, fn, args, done):
        if self.web is None:
            done(None, "no web view")
            return
        # Parameters travel as arguments, never as JavaScript source.  The
        # completion handler receives the promise result of PDFApp's function.
        script = """
const api = window.PDFApp;
if (!api || typeof api[fn] !== "function") {
  throw new Error("missing PDFApp." + fn);
}
return api[fn].apply(api, JSON.parse(args));
"""
        values = {"fn": str(fn), "args": json.dumps(list(args), ensure_ascii=False)}
        self.web.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
            script, values, None, WKContentWorld.pageWorld(),
            lambda result, error: done(result, error))

    @objc.python_method
    def apply_state(self, name, dirty, doc, can_undo, saved):
        if self.win is not None:
            self.win.setTitle_(name if doc and name else APP_NAME)
            self.win.setDocumentEdited_(bool(dirty))
        has_doc = bool(doc)
        self.menu_items["save"].setEnabled_(has_doc)
        self.menu_items["reveal"].setEnabled_(bool(saved))
        self.menu_items["undo"].setEnabled_(has_doc)   # always for a doc: focus may be an input
        self.menu_items["redo"].setEnabled_(has_doc)
        self.menu_items["find"].setEnabled_(has_doc)
        for key in ("zoomIn", "zoomInEq", "zoomOut", "zoomReset"):
            self.menu_items[key].setEnabled_(has_doc)

    @objc.python_method
    def reply_quit(self, yes):
        NSApplication.sharedApplication().replyToApplicationShouldTerminate_(bool(yes))

    @objc.python_method
    def open_path(self, path):
        if self.controller is not None:
            self.controller.open_path(path)

    def openPath_(self, path):
        self.open_path(path)

    # -------------------------------------------------------------- menu actions
    def openDoc_(self, _sender):
        self.command("open")

    def saveDoc_(self, _sender):
        self.command("save")

    def revealDoc_(self, _sender):
        self.command("reveal")

    def undoEdit_(self, _sender):
        self.command("undo")

    def redoEdit_(self, _sender):
        self.command("redo")

    def findText_(self, _sender):
        self.command("find")

    def zoomIn_(self, _sender):
        self.command("zoomIn")

    def zoomOut_(self, _sender):
        self.command("zoomOut")

    def zoomReset_(self, _sender):
        self.command("zoomReset")

    @objc.python_method
    def command(self, name):
        if self.controller is not None:
            self.controller.command(name)

    def showLog_(self, _sender):
        from .app import LOG_FILE
        NSWorkspace.sharedWorkspace().openURL_(
            NSURL.fileURLWithPath_(str(LOG_FILE)))

    # --------------------------------------------------------------- window delegate
    def windowShouldClose_(self, _sender):
        if self.controller is not None:
            self.controller.close_requested()
        return False                            # the window hides, never closes

    # ------------------------------------------------------------- web view delegate
    def webView_decidePolicyForNavigationAction_decisionHandler_(
            self, _web, action, handler):
        url = ""
        try:
            request = action.request()
            nsurl = request.URL() if request is not None else None
            url = str(nsurl.absoluteString()) if nsurl is not None else ""
        except Exception:
            pass
        decision = self.controller.navigation(url) if self.controller else "deny"
        if decision == "allow":
            handler(WKNavigationActionPolicyAllow)
        else:
            if decision == "external":
                try:
                    NSWorkspace.sharedWorkspace().openURL_(
                        NSURL.URLWithString_(url))
                except Exception as ex:
                    log.warning("cannot open external link %s: %s", url, ex)
            handler(WKNavigationActionPolicyCancel)

    def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(
            self, _web, _configuration, action, _features):
        url = ""
        try:
            nsurl = action.request().URL()
            url = str(nsurl.absoluteString()) if nsurl is not None else ""
        except Exception:
            pass
        decision = self.controller.navigation(url) if self.controller else "deny"
        if decision == "external":
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url))
        elif decision == "allow":
            self.web.loadRequest_(action.request())
        return None

    def webView_runJavaScriptAlertPanelWithMessage_initiatedByFrame_completionHandler_(
            self, _web, message, _frame, handler):
        alert = NSAlert.alloc().init()
        alert.setMessageText_(str(message))
        alert.addButtonWithTitle_("好")
        alert.beginSheetModalForWindow_completionHandler_(
            self.win, lambda _resp: handler())

    def webView_runJavaScriptConfirmPanelWithMessage_initiatedByFrame_completionHandler_(
            self, _web, message, _frame, handler):
        alert = NSAlert.alloc().init()
        alert.setMessageText_(str(message))
        alert.addButtonWithTitle_("好")
        alert.addButtonWithTitle_("取消")

        def finished(resp):
            handler(resp == NSAlertFirstButtonReturn)
        alert.beginSheetModalForWindow_completionHandler_(self.win, finished)

    def webViewWebContentProcessDidTerminate_(self, _web):
        if self.controller is not None:
            self.controller.page_gone()


# ------------------------------------------------------------------------ run

def run(srv, thread, port) -> None:
    """Main-thread entry point after the server is listening."""
    global _delegate
    nsapp = NSApplication.sharedApplication()
    nsapp.setActivationPolicy_(NSApplicationActivationPolicyRegular)
    _delegate = Delegate.alloc().init()
    _delegate.srv = srv
    _delegate.thread = thread
    _delegate.port = port
    nsapp.setDelegate_(_delegate)
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        1.0, _delegate, "tick:", None, True)
    AppHelper.runEventLoop(installInterrupt=False)