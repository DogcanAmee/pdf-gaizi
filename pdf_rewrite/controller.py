"""Window/page decisions that do not need AppKit.

The Mac window feeds page messages and menu/open/close/quit requests here; the
controller decides what the page should be asked to do.  The view interface is
small so this can be exercised on Linux:

    load(path), call(fn, args, done), show(), hide(),
    set_state(name, dirty, doc, can_undo, saved), reply_quit(bool)
"""
from __future__ import annotations

from urllib.parse import urlsplit

COMMANDS = frozenset({"open", "save", "undo", "redo", "find",
                      "zoomIn", "zoomOut", "zoomReset", "reveal"})
STATE_KEYS = ("doc", "dirty", "canUndo", "name", "saved")


def _port_of(parts) -> int | None:
    """The URL's explicit port, or its scheme's default; None when invalid."""
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None:
        return port
    return {"http": 80, "https": 443}.get(parts.scheme)


class Controller:
    def __init__(self, view, issue_token, origin):
        self.view = view
        self.issue_token = issue_token
        parts = urlsplit(origin)
        port = _port_of(parts)
        if parts.scheme not in ("http", "https") or not parts.hostname or port is None:
            raise ValueError(f"bad origin: {origin!r}")
        self.origin = (parts.scheme, parts.hostname.lower(), port)
        self.ready = False
        self.name = ""
        self.dirty = False
        self.doc = False
        self.can_undo = False
        self.saved = False
        self.pending_path = None
        self._asking = None                 # "close" | "quit" while requestLeave is up
        self._generation = 0                # bumped when the page dies; late answers ignored

    # ------------------------------------------------------------- page input
    def on_message(self, m: dict) -> None:
        if not isinstance(m, dict):
            return
        kind = m.get("type")
        if kind == "ready":
            self.ready = True
            if self.pending_path is not None:
                path, self.pending_path = self.pending_path, None
                self._open_ready(path)
        elif kind == "state":
            if any(k not in m for k in STATE_KEYS):
                return
            self.name = "" if m["name"] is None else str(m["name"])
            self.dirty = bool(m["dirty"])
            self.doc = bool(m["doc"])
            self.can_undo = bool(m["canUndo"])
            self.saved = bool(m["saved"])
            self.view.set_state(self.name, self.dirty, self.doc,
                                self.can_undo, self.saved)
        # unknown messages are ignored

    # --------------------------------------------------------------- actions
    def open_path(self, path: str) -> None:
        self.view.show()
        if not self.ready:
            self.pending_path = path        # a later one replaces an earlier one
            return
        self._open_ready(path)

    def _open_ready(self, path: str) -> None:
        # The token is only minted when the page can actually use it.
        token = self.issue_token(path)
        self.view.call("openToken", [token], lambda result, error: None)

    def command(self, name: str) -> None:
        if name not in COMMANDS:
            raise ValueError(f"unknown command: {name!r}")
        self.view.show()
        if not self.ready or self._asking is not None:
            return
        if name != "open" and not self.doc:
            return                              # B: without a file only open does anything
        self.view.call("command", [name], lambda result, error: None)

    def close_requested(self) -> None:
        if not self.ready:
            self.view.hide()
            return
        if self._asking is not None:
            return                          # ⌘W twice asks once
        self._asking = "close"
        generation = self._generation

        def done(result, error):
            if generation != self._generation:
                return
            self._asking = None
            if error:
                self.ready = False
                self._generation += 1
                self.view.hide()
                self.view.load("/")        # the draft survives; the home page offers it
            elif result:
                self.view.hide()

        self.view.call("requestLeave", [], done)

    def quit_requested(self) -> str:
        if not self.ready or not self.doc:
            return "now"                    # self.dirty may be old: with a file open the page asks the server
        if self._asking is not None:
            return "cancel"
        self.view.show()
        self._asking = "quit"
        generation = self._generation

        def done(result, error):
            if generation != self._generation:
                return
            self._asking = None
            self.view.reply_quit(bool(error) or bool(result))

        self.view.call("requestLeave", [], done)
        return "later"

    def reopen(self) -> None:
        self.view.show()

    def page_gone(self) -> None:
        self.ready = False
        self.name = ""
        self.dirty = False
        self.doc = False
        self.can_undo = False
        self.saved = False
        self.pending_path = None
        self._generation += 1               # ignore every answer from the dead page
        asking, self._asking = self._asking, None
        self.view.set_state("", False, False, False, False)
        if asking == "quit":
            self.view.reply_quit(True)
        elif asking == "close":
            self.view.hide()
        self.view.load("/")

    # ---------------------------------------------------------------- security
    def trusted(self, main_frame, scheme, host, port) -> bool:
        if not main_frame:
            return False
        try:
            port = int(port)
        except (TypeError, ValueError):
            return False
        return (str(scheme).lower(), str(host).lower(), port) == self.origin

    def navigation(self, url: str) -> str:
        if not isinstance(url, str) or not url:
            return "deny"
        try:
            parts = urlsplit(url)
            port = _port_of(parts)
        except ValueError:
            return "deny"
        if parts.scheme not in ("http", "https") or not parts.hostname or port is None:
            return "deny"
        if (parts.scheme, parts.hostname.lower(), port) == self.origin:
            return "allow"
        if parts.scheme == "https":
            return "external"
        return "deny"