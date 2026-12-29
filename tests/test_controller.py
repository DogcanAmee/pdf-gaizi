"""What the window does and when (pdf_rewrite/controller.py), without AppKit.

FakeView records calls; finish() answers the oldest unanswered call to the page.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pdf_rewrite.controller import Controller  # noqa: E402

ORIGIN = "http://127.0.0.1:7788"


class FakeView:
    def __init__(self):
        self.log, self.waiting, self.visible, self.state = [], [], False, None

    def load(self, path): self.log.append(("load", path))
    def show(self): self.visible = True
    def hide(self): self.visible = False
    def reply_quit(self, yes): self.log.append(("quit", yes))

    def call(self, fn, args, done):
        self.log.append((fn, *args))
        self.waiting.append(done)

    def set_state(self, name, dirty, doc, can_undo, saved):
        self.state = (name, dirty, doc, can_undo, saved)

    def finish(self, result=None, error=None):
        self.waiting.pop(0)(result, error)

    def take(self):
        out, self.log = self.log, []
        return out


class Case(unittest.TestCase):
    def setUp(self):
        self.v = FakeView()
        self.issued = []
        self.c = Controller(self.v, lambda p: self.issued.append(p) or f"tok{len(self.issued)}", ORIGIN)

    def ready(self, dirty=None):
        self.c.on_message({"type": "ready"})
        if dirty is not None:
            self.c.on_message({"type": "state", "doc": True, "dirty": dirty, "canUndo": dirty,
                               "name": "合同.pdf", "saved": False})
        self.v.show()
        self.v.take()


class Opening(Case):
    def test_before_the_page_is_ready(self):
        self.c.open_path("/a.pdf")
        self.c.open_path("/b.pdf")
        self.assertTrue(self.v.visible)
        self.assertEqual((self.v.take(), self.issued), ([], []))     # the token is not spent early
        self.c.on_message({"type": "ready"})
        self.assertEqual((self.v.take(), self.issued), ([("openToken", "tok1")], ["/b.pdf"]))
        self.c.on_message({"type": "ready"})
        self.assertEqual(self.v.take(), [])

    def test_when_ready(self):
        self.ready()
        self.v.hide()
        self.c.open_path("/a.pdf")
        self.assertTrue(self.v.visible)
        self.assertEqual(self.v.take(), [("openToken", "tok1")])

    def test_state_reaches_the_title(self):
        self.ready(dirty=True)
        self.assertEqual(self.v.state, ("合同.pdf", True, True, True, False))

    def test_unknown_messages_ignored(self):
        for m in ({}, {"type": "nope"}, {"type": "state"}, {"type": None}):
            self.c.on_message(m)
        self.assertEqual(self.v.take(), [])


class Commands(Case):
    def test_all(self):
        self.ready(dirty=True)
        self.v.hide()
        for n in ("open", "save", "undo", "redo", "find", "zoomIn", "zoomOut", "zoomReset", "reveal"):
            self.c.command(n)
            self.assertEqual(self.v.take(), [("command", n)])
        self.assertTrue(self.v.visible)
        with self.assertRaises(ValueError):
            self.c.command("eval")

    def test_not_while_loading_or_asking(self):
        self.c.command("save")
        self.assertEqual(self.v.take(), [])
        self.ready(dirty=True)
        self.c.close_requested()
        self.v.take()
        self.c.command("undo")
        self.assertEqual(self.v.take(), [])
        self.v.finish(False)
        self.c.command("undo")
        self.assertEqual(self.v.take(), [("command", "undo")])


class Closing(Case):
    def test_stay_or_go(self):
        self.ready(dirty=True)
        self.c.close_requested()
        self.c.close_requested()                     # ⌘W twice asks once
        self.assertEqual(self.v.take(), [("requestLeave",)])
        self.v.finish(False)
        self.assertTrue(self.v.visible)
        self.c.close_requested()
        self.assertTrue(self.v.visible)
        self.v.finish(True)
        self.assertFalse(self.v.visible)
        self.c.reopen()
        self.assertTrue(self.v.visible)

    def test_page_not_loaded(self):
        self.v.show()
        self.c.close_requested()
        self.assertEqual((self.v.visible, self.v.take()), (False, []))

    def test_page_broken(self):
        self.ready(dirty=True)
        self.c.close_requested()
        self.v.take()
        self.v.finish(error="gone")
        self.assertEqual((self.v.visible, self.v.take()), (False, [("load", "/")]))
        self.c.open_path("/a.pdf")                   # waits for the reloaded page
        self.assertEqual(self.v.take(), [])
        self.ready_again()

    def ready_again(self):
        self.c.on_message({"type": "ready"})
        self.assertEqual(self.v.take(), [("openToken", "tok1")])


class Quitting(Case):
    def test_nothing_to_lose(self):
        self.assertEqual(self.c.quit_requested(), "now")
        self.ready()
        self.assertEqual(self.c.quit_requested(), "now")
        self.assertEqual(self.v.take(), [])

    def test_open_file_last_heard_of_as_saved(self):
        """The saved file may have been replaced since the page last spoke: the page asks the server."""
        for answer in (False, True):
            self.ready(dirty=False)
            self.assertEqual(self.c.quit_requested(), "later")
            self.assertEqual(self.v.take(), [("requestLeave",)])
            self.v.finish(answer)
            self.assertEqual(self.v.take(), [("quit", answer)])

    def test_unsaved(self):
        for answer in (False, True):
            self.ready(dirty=True)
            self.v.hide()
            self.assertEqual(self.c.quit_requested(), "later")
            self.assertTrue(self.v.visible)
            self.assertEqual(self.v.take(), [("requestLeave",)])
            self.assertEqual(self.c.quit_requested(), "cancel")
            self.v.finish(answer)
            self.assertEqual(self.v.take(), [("quit", answer)])

    def test_while_the_close_question_is_up(self):
        self.ready(dirty=True)
        self.c.close_requested()
        self.assertEqual(self.c.quit_requested(), "cancel")
        self.v.finish(False)
        self.assertEqual(self.c.quit_requested(), "later")

    def test_page_broken(self):
        self.ready(dirty=True)
        self.c.quit_requested()
        self.v.take()
        self.v.finish(error="gone")
        self.assertIn(("quit", True), self.v.take())


class PageGone(Case):
    def test_idle(self):
        self.ready(dirty=True)
        self.c.page_gone()
        self.assertEqual(self.v.take(), [("load", "/")])
        self.assertEqual(self.v.state[1:3], (False, False))
        self.assertEqual(self.c.quit_requested(), "now")

    def test_while_quitting(self):
        self.ready(dirty=True)
        self.c.quit_requested()
        self.v.take()
        self.c.page_gone()
        self.assertEqual(self.v.take().count(("quit", True)), 1)
        self.v.finish(error="late")
        self.assertNotIn("quit", [x[0] for x in self.v.take()])

    def test_while_closing(self):
        self.ready(dirty=True)
        self.c.close_requested()
        self.c.page_gone()
        self.assertFalse(self.v.visible)
        self.v.show()
        self.ready()
        self.v.finish(True)                          # late answer of the dead page
        self.assertTrue(self.v.visible)
        self.assertEqual(self.v.take(), [])


class Security(Case):
    def test_navigation(self):
        n = self.c.navigation
        for u in (ORIGIN, ORIGIN + "/", ORIGIN + "/?open=x"):
            self.assertEqual(n(u), "allow", u)
        for u in ("https://apps.apple.com/x", "https://127.0.0.1:7788/"):
            self.assertEqual(n(u), "external", u)
        for u in (ORIGIN + "@evil.com/", "http://127.0.0.1:77881/", "http://127.0.0.1:7789/",
                  "http://localhost:7788/", "http://evil.com/", "file:///etc/passwd", "javascript:alert(1)",
                  "data:text/html,x", "about:blank", "", "http://127.0.0.1:bad/", "ftp://x/"):
            self.assertEqual(n(u), "deny", u)

    def test_who_may_send_messages(self):
        t = self.c.trusted
        self.assertTrue(t(True, "http", "127.0.0.1", 7788))
        for bad in ((False, "http", "127.0.0.1", 7788), (True, "https", "127.0.0.1", 7788),
                    (True, "http", "localhost", 7788), (True, "http", "127.0.0.1", 7789),
                    (True, "http", "evil.com", 7788), (True, "", "", 0)):
            self.assertFalse(t(*bad), bad)


if __name__ == "__main__":
    unittest.main()
