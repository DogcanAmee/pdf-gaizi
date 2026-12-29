"""Unsaved changes, drafts that survive a crash, recent files, show in Finder.

Uses synthetic PDFs and a temporary data directory. A crash is imitated by forgetting the sessions
without /close, so only what is on disk is left.
"""
import base64
import hashlib
import io
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from fastapi import HTTPException  # noqa: E402

import origin_accept  # noqa: E402
import pymupdf as fitz  # noqa: E402
import synth  # noqa: E402
from pdf_rewrite import server  # noqa: E402
from pdf_rewrite.fonts import LocalFontIndex  # noqa: E402


def sha(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


class Base(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        ok, why = synth.font_ok()
        if not ok:
            raise RuntimeError(f"synthetic PDFs cannot be made: {why}")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name).resolve()
        cls.fonts = synth.font_dir(cls.tmp)
        cls._env = mock.patch.dict(os.environ, {"PDF_REWRITE_FONT_DIRS": str(cls.fonts)})
        cls._env.start()
        cls.src = {k: synth.make(cls.tmp, k) for k in ("table", "form")}
        cls.src["mixed"] = cls.tmp / "synth_mixed.pdf"           # pages 0-2 the table, page 3 the form
        with fitz.open(cls.src["table"]) as d, fitz.open(cls.src["form"]) as f:
            d.insert_pdf(f)
            d.save(cls.src["mixed"])

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        server._font_index = None
        cls._tmp.cleanup()

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=self.tmp))
        self.data = self.dir / "data"
        server._font_index = LocalFontIndex([str(self.fonts)])
        p = mock.patch.object(server, "data_dir", self.data)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.forget)

    # helpers
    def forget(self):
        for s in list(server.SESSIONS.values()):
            s.close()
        server.SESSIONS.clear()

    def crash(self):
        self.forget()
        server.SIGNATURES.clear()

    def copy(self, kind="table", name=""):
        p = self.dir / f"{name or kind}.pdf"
        shutil.copyfile(self.src[kind], p)
        return p

    def open(self, kind="table", name=""):
        p = self.copy(kind, name)
        return server.open_doc(server.OpenReq(path=str(p)))["doc_id"], p

    def edit(self, doc, old="素食鸡", new="牛肉丸", page=0):
        run = next(r for r in server.runs(doc, page) if r["text"] == old)
        return server.replace(server.ReplaceReq(doc=doc, page=page, bbox=run["bbox"], text=new))

    def undo(self, doc):
        return server.undo(server.DocReq(doc=doc))

    def dirty(self, doc):
        return server.state(doc)["dirty"]

    def files(self):
        return sorted((self.data / "drafts").glob("*")) if (self.data / "drafts").exists() else []

    def resume(self, i=0):
        return server.draft_resume(server.DraftReq(id=server.home()["drafts"][i]["id"]))

    def refused(self, code, fn, *a):
        with self.assertRaises(HTTPException) as cm:
            fn(*a)
        self.assertEqual(cm.exception.status_code, code, cm.exception.detail)
        return cm.exception.detail


class Dirty(Base):
    def test_follows_changes_undo_and_save(self):
        doc, p = self.open()
        st = server.state(doc)
        self.assertEqual((st["doc_id"], st["name"], st["path"], st["dirty"], st["can_undo"], st["edits"]),
                         (doc, "table.pdf", str(p), False, False, 0))
        self.edit(doc)
        st = server.state(doc)
        self.assertEqual((st["dirty"], st["can_undo"], st["edits"], st["draft_ok"]), (True, True, 1, True))
        self.undo(doc)
        self.assertFalse(self.dirty(doc))
        self.edit(doc)
        self.assertTrue(server.save(server.SaveReq(doc=doc))["ok"])
        self.assertFalse(self.dirty(doc))
        self.assertTrue(server.state(doc)["can_undo"])
        self.undo(doc)                              # the saved file still has the change
        self.assertTrue(self.dirty(doc))

    def test_failed_check_is_not_saved(self):
        doc, _ = self.open()
        self.edit(doc)
        with mock.patch.object(server, "_check_overlays", return_value={
                "checked": 1, "failures": ["x"], "approximate_fields": []}):
            self.assertFalse(server.save(server.SaveReq(doc=doc))["ok"])
        self.assertTrue(self.dirty(doc))
        self.assertEqual(len(self.files()), 1)

    def test_file_exists_conflict_is_not_saved(self):
        doc, p = self.open()
        self.edit(doc)
        p.with_name("table_edited.pdf").write_bytes(b"someone else's")
        self.refused(409, server.save, server.SaveReq(doc=doc))
        self.assertTrue(self.dirty(doc))
        self.assertEqual(len(self.files()), 1)


class SavedFileReplaced(Base):
    """Saved, then another program changes or deletes the file: the changes are in no file."""
    def saved(self):
        self.n = getattr(self, "n", 0) + 1           # its own file each time
        doc, _ = self.open(name=f"table{self.n}")
        self.edit(doc)
        out = Path(server.save(server.SaveReq(doc=doc))["path"])
        self.assertFalse(self.dirty(doc))
        self.assertEqual(self.files(), [])
        return doc, out

    def test_state_says_unsaved_and_the_draft_is_back(self):
        for spoil in (lambda f: f.write_bytes(b"someone else's"), Path.unlink):
            doc, out = self.saved()
            spoil(out)
            self.assertTrue(self.dirty(doc))
            self.assertEqual(len(self.files()), 1)
            self.crash()
            got = self.resume()
            self.assertTrue(got["unsaved"])
            self.assertEqual(len(got["edits"]), 1)
            server.close(server.DocReq(doc=got["doc_id"]))

    def test_opening_again_notices(self):
        doc, out = self.saved()
        path = server.state(doc)["path"]
        out.unlink()
        self.assertTrue(server.open_doc(server.OpenReq(path=path))["unsaved"])
        self.assertEqual(len(self.files()), 1)

    def test_leaving_asks_the_file_once_more(self):
        """/close with only_saved: no word that it is saved, and nothing thrown away, unless it is."""
        for spoil in (lambda f: f.write_bytes(b"someone else's"), Path.unlink):
            doc, out = self.saved()
            spoil(out)
            why = self.refused(409, server.close, server.CloseReq(doc=doc, only_saved=True))
            self.assertIn("没有保存住", why)
            self.assertEqual((server.state(doc)["edits"], len(self.files())), (1, 1))
            server.close(server.CloseReq(doc=doc))               # 「不保存」
            self.assertEqual((server.SESSIONS, self.files()), ({}, []))
        doc, _ = self.saved()
        self.assertTrue(server.close(server.CloseReq(doc=doc, only_saved=True))["closed"])

    def back_to_saved(self, meanwhile):
        """Save, change more, crash, resume, undo: the operations are the saved ones again."""
        doc, out = self.saved()
        self.edit(doc, "乌鸡蛋", "牛肉")
        self.crash()
        meanwhile(out)
        doc = self.resume()["doc_id"]
        self.undo(doc)
        dirty = self.dirty(doc)
        self.assertEqual(len(self.files()), int(dirty))
        server.close(server.DocReq(doc=doc))
        return dirty

    def test_remembered_across_a_crash(self):
        self.assertFalse(self.back_to_saved(lambda out: None))
        self.assertTrue(self.back_to_saved(lambda out: out.write_bytes(b"someone else's")))
        self.assertTrue(self.back_to_saved(Path.unlink))

    def test_draft_that_does_not_name_the_file(self):
        """Drafts written before saved_file existed: saved cannot be confirmed."""
        def strip(_out):
            f, = self.files()
            data = json.loads(f.read_text(encoding="utf-8"))
            del data["saved_file"]
            f.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.back_to_saved(strip))

    def test_fonts_of_added_text_are_not_part_of_it(self):
        """A replay sets them in no fixed order; stored, a resumed file could look changed."""
        doc, _ = self.open()
        server.add(server.AddReq(doc=doc, page=0, x=60, y=400, text="牛肉丸"))
        op = server.SESSIONS[doc].ops[0]
        self.assertTrue(op.fonts)
        self.assertNotIn("fonts", server.drafts.encode(op)["#fields"])


class DraftFile(Base):
    def test_written_after_every_kind_of_change(self):
        doc, _ = self.open("mixed")
        seen = []

        def changed(what):
            f = self.files()
            self.assertEqual(len(f), 1, what)
            body = f[0].read_bytes()
            self.assertNotIn(body, seen, f"{what}: the draft did not change")
            seen.append(body)

        fs = {f["name"]: f for f in server.fields(doc, 3)}
        server.fill(server.FieldReq(doc=doc, page=3, name="name", rect=fs["name"]["rect"], value="Alice"))
        changed("fields")
        r = server.sig_upload(server.SigUpload(data_url=self.png()))
        server.sig_place(server.SigPlace(doc=doc, page=0, sig=r["sig"], x=100, y=300))
        changed("sig/place")
        server.add(server.AddReq(doc=doc, page=0, x=60, y=400, text="牛肉丸"))
        changed("add")
        server.pages_insert(server.InsertReq(doc=doc, at=1))
        changed("pages/insert")
        server.pages_rotate(server.RotateReq(doc=doc, positions=[0], degrees=90))
        changed("pages/rotate")
        server.remove(server.RemoveReq(doc=doc, op=0))
        changed("remove")
        self.edit(doc)
        changed("replace")

    def png(self):
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (200, 80), "white")
        ImageDraw.Draw(im).line((10, 60, 90, 10, 180, 60), fill="black", width=5)
        b = io.BytesIO()
        im.save(b, "PNG")
        return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()

    def test_find_replace_and_batch_undo(self):
        doc, _ = self.open()
        q = {"doc": doc, "query": "鸡", "replacement": "鸭"}
        hits = server.find(server.FindReq(**q))["hits"]
        refs = [server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")}) for h in hits]
        cells = server.find_replace(server.FindApplyReq(**q, hits=refs))["cells"]
        self.assertEqual(server.home()["drafts"], [])        # still open: not offered
        self.crash()
        self.assertEqual(server.home()["drafts"][0]["changes"], cells)
        doc = self.resume()["doc_id"]
        self.assertEqual(server.find(server.FindReq(**{**q, "doc": doc}))["hits"], [])
        self.assertEqual(self.undo(doc)["edits"], 0)         # the whole batch at once
        self.assertEqual(len(server.find(server.FindReq(**{**q, "doc": doc}))["hits"]), len(hits))
        self.assertEqual(self.files(), [])

    def test_private(self):
        doc, _ = self.open()
        self.edit(doc)
        f, = self.files()
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.data / "recents.json").stat().st_mode), 0o600)

    def test_removed_when_no_longer_needed(self):
        doc, p = self.open()
        self.edit(doc)
        self.undo(doc)
        self.assertEqual(self.files(), [], "undone")
        self.edit(doc)
        server.save(server.SaveReq(doc=doc))
        self.assertEqual(self.files(), [], "saved")
        self.edit(doc, "牛肉丸", "素食鸡")
        self.assertEqual(len(self.files()), 1)
        server.close(server.DocReq(doc=doc))
        self.assertEqual(self.files(), [], "closed")
        doc = server.open_doc(server.OpenReq(path=str(p)))["doc_id"]
        self.edit(doc)
        server.open_doc(server.OpenReq(path=str(p), fresh=True))
        self.assertEqual(self.files(), [], "started over")

    def test_off_by_default(self):
        with mock.patch.object(server, "data_dir", None):
            doc, _ = self.open()
            self.edit(doc)
            self.assertTrue(self.dirty(doc))
            self.assertEqual((server.home()["recents"], server.home()["drafts"]), ([], []))
        self.assertFalse(self.data.exists())

    def test_disk_trouble_does_not_lose_the_edit(self):
        self.dir.joinpath("data").write_text("a file where the folder should be")
        doc, _ = self.open()
        self.edit(doc)
        st = server.state(doc)
        self.assertEqual((st["edits"], st["dirty"], st["draft_ok"]), (1, True, False))

    def test_nothing_of_the_text_in_the_log(self):
        with self.assertLogs("pdf_rewrite", "INFO") as cm:
            doc, _ = self.open()
            self.edit(doc)
            self.crash()
            self.resume()
        self.assertNotRegex("\n".join(cm.output), "牛肉丸|素食鸡")


class Resume(Base):
    def test_everything_comes_back(self):
        doc, p = self.open("mixed")
        before = sha(p)
        other = self.copy("table", "other")
        fs = {f["name"]: f for f in server.fields(doc, 3)}
        self.edit(doc)
        server.fill(server.FieldReq(doc=doc, page=3, name="name", rect=fs["name"]["rect"], value="Alice"))
        server.fill(server.FieldReq(doc=doc, page=3, name="paid", rect=fs["paid"]["rect"], value=True))
        r = server.sig_upload(server.SigUpload(data_url=DraftFile.png(self)))
        server.sig_place(server.SigPlace(doc=doc, page=0, sig=r["sig"], x=100, y=300))
        server.add(server.AddReq(doc=doc, page=0, x=60, y=400, text="牛肉丸"))
        server.pages_insert(server.InsertReq(doc=doc, at=1, path=str(other), ranges="1,3"))
        server.pages_insert(server.InsertReq(doc=doc, at=0))
        server.pages_rotate(server.RotateReq(doc=doc, positions=[1], degrees=90))

        def shape(d):
            return (server.runs(d, 0), server.items(d, 0), server.items(d, 3), server.fields(d, 3), server.layout(d),
                    server.page_png(d, 0).body, server.page_png(d, 3).body)
        want = shape(doc)
        self.crash()
        d = server.home()["drafts"]
        self.assertEqual([(x["name"], x["changes"]) for x in d], [("mixed.pdf", 8)])
        got = self.resume()
        self.assertEqual((got["path"], got["pages"], len(got["edits"]), len(got["layout"])), (str(p), 4, 8, 7))
        self.assertEqual(shape(got["doc_id"]), want)
        self.assertTrue(self.dirty(got["doc_id"]))
        s = server.save(server.SaveReq(doc=got["doc_id"]))
        self.assertTrue(s["ok"], s)
        self.assertEqual(self.files(), [])
        self.assertEqual(sha(p), before)

    def test_goes_on_after_resuming(self):
        doc, _ = self.open()
        self.edit(doc)
        self.crash()
        doc = self.resume()["doc_id"]
        self.edit(doc, "牛肉丸", "素食鸡")               # the edited cell keeps its original room
        self.assertEqual(len(self.files()), 1)           # the same draft, not a second one
        self.crash()
        self.assertEqual(server.home()["drafts"][0]["changes"], 2)
        doc = self.resume()["doc_id"]
        self.undo(doc)
        self.undo(doc)
        self.assertEqual(self.files(), [])
        self.assertFalse(self.dirty(doc))

    def test_our_own_saved_file_is_still_ours(self):
        doc, p = self.open()
        self.edit(doc)
        out = server.save(server.SaveReq(doc=doc))["path"]
        self.edit(doc, "牛肉丸", "素食鸡")
        self.crash()
        doc = self.resume()["doc_id"]
        s = server.save(server.SaveReq(doc=doc))         # no 409: we wrote it
        self.assertEqual((s["ok"], s["path"]), (True, out))

    def test_open_again_leaves_the_old_draft_alone(self):
        doc, p = self.open()
        self.edit(doc)
        self.crash()
        r = server.open_doc(server.OpenReq(path=str(p)))
        self.assertEqual([(d["name"], d["changes"]) for d in r["drafts"]], [("table.pdf", 1)])
        self.assertEqual(r["edits"], [])
        self.edit(r["doc_id"], "素食鸡", "鸡")
        self.assertEqual(len(self.files()), 2)
        server.close(server.DocReq(doc=r["doc_id"]))
        self.assertEqual(len(self.files()), 1)

    def test_original_changed_or_gone(self):
        doc, p = self.open()
        self.edit(doc)
        self.crash()
        os.utime(p, (1, 1))                              # touched, same content: fine
        self.resume()
        self.crash()
        good = p.read_bytes()
        p.write_bytes(good + b"\n%changed\n")
        self.assertRegex(self.refused(409, self.resume), r"table\.pdf")
        p.unlink()
        self.assertRegex(self.refused(404, self.resume), r"table\.pdf")
        self.assertEqual(server.SESSIONS, {})
        p.write_bytes(good)
        self.resume()                                    # the draft was kept all along

    def test_inserted_pdf_changed_or_gone(self):
        doc, _ = self.open("form")
        other = self.copy("table", "other")
        server.pages_insert(server.InsertReq(doc=doc, at=1, path=str(other)))
        self.crash()
        good = other.read_bytes()
        other.write_bytes(good + b"\n%changed\n")
        self.assertRegex(self.refused(409, self.resume), r"other\.pdf")
        other.unlink()
        self.assertRegex(self.refused(409, self.resume), r"other\.pdf")
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(server.SESSIONS, {})

    def test_inserted_pdf_no_longer_used(self):
        """The insert was undone: its file does not matter, in new drafts and in older ones that list it."""
        doc, _ = self.open()
        other = self.copy("form", "other")
        server.pages_insert(server.InsertReq(doc=doc, at=1, path=str(other)))
        f, = self.files()
        listed = json.loads(f.read_text(encoding="utf-8"))["sources"]
        self.assertEqual(len(listed), 1)
        self.undo(doc)
        self.edit(doc)
        self.crash()
        other.unlink()
        f, = self.files()
        data = json.loads(f.read_text(encoding="utf-8"))
        self.assertEqual(data["sources"], {})
        f.write_text(json.dumps({**data, "sources": listed}), encoding="utf-8")       # an older draft
        got = self.resume()
        self.assertEqual((len(got["edits"]), len(got["layout"])), (1, got["pages"]))
        self.assertTrue(server.save(server.SaveReq(doc=got["doc_id"]))["ok"])

    def test_inserting_a_changed_file_again_takes_the_new_one(self):
        doc, _ = self.open()
        other = self.copy("form", "other")
        req = server.InsertReq(doc=doc, at=1, path=str(other))
        server.pages_insert(req)
        before = server.thumb(doc, 1).body
        self.undo(doc)
        with fitz.open(other) as d:
            d[0].draw_rect((50, 300, 300, 600), fill=(0, 0, 0))
            new = d.tobytes()
        other.write_bytes(new)
        server.pages_insert(req)
        after = server.thumb(doc, 1).body
        self.assertNotEqual(after, before)
        self.crash()                                             # and the draft lists that one
        self.assertEqual(server.thumb(self.resume()["doc_id"], 1).body, after)

    def swapped_after_reading(self, path, new):
        """Another program replaces path right after it was read once."""
        real, left = Path.read_bytes, [new]

        def read(p):
            data = real(p)
            if p == path and left:
                p.write_bytes(left.pop())
            return data
        return mock.patch.object(Path, "read_bytes", read)

    def test_the_content_checked_is_the_content_opened(self):
        doc, p = self.open()
        other = self.copy("form", "other")
        server.pages_insert(server.InsertReq(doc=doc, at=1, path=str(other)))
        self.edit(doc)
        want = [server.thumb(doc, i).body for i in (0, 1)]
        self.crash()
        old = p.read_bytes()

        def revised(f):
            with fitz.open(f) as d:
                d[0].insert_text((45, 400), "Different revision")
                return d.tobytes()
        with self.swapped_after_reading(p, revised(p)), self.swapped_after_reading(other, revised(other)):
            got = self.resume()["doc_id"]
        self.assertNotEqual(p.read_bytes(), old)                                       # it did happen
        self.assertEqual([server.thumb(got, i).body for i in (0, 1)], want)
        self.edit(got, "乌鸡蛋", "鸡蛋")                          # replays start from the same content
        s = server.save(server.SaveReq(doc=got))
        self.assertTrue(s["ok"], s)
        with fitz.open(s["path"]) as d:
            self.assertNotIn("Different revision", "".join(pg.get_text() for pg in d))
        self.crash()                                             # and the new version is refused
        self.assertEqual(server.home()["drafts"], [])

    def test_broken_draft_is_skipped_not_deleted(self):
        doc, _ = self.open()
        self.edit(doc)
        self.crash()
        bad = self.data / "drafts" / "deadbeef.json"
        bad.write_text('{"half": ')
        self.assertEqual(len(server.home()["drafts"]), 1)
        self.assertTrue(bad.exists())

    def test_discard_and_bad_ids(self):
        doc, _ = self.open()
        self.edit(doc)
        self.crash()
        victim = self.data / "keep.json"
        victim.write_text("{}")
        for bad in ("../keep", "nope", "", "/etc/passwd", "ABC", "a/b"):
            self.refused(404, server.draft_discard, server.DraftReq(id=bad))
            self.refused(404, server.draft_resume, server.DraftReq(id=bad))
        self.assertTrue(victim.exists())
        self.assertEqual(server.draft_discard(server.DraftReq(id=server.home()["drafts"][0]["id"])), {"ok": True})
        self.assertEqual((self.files(), server.home()["drafts"]), ([], []))


class Home(Base):
    def test_current_and_recents(self):
        self.assertEqual(server.home(), {"current": None, "recents": [], "drafts": []})
        a, pa = self.open("table", "a")
        b, pb = self.open("table", "b")
        self.assertEqual(server.home()["current"], {"doc_id": b, "path": str(pb), "name": "b.pdf"})
        server.open_doc(server.OpenReq(path=str(pa)))
        h = server.home()
        self.assertEqual([r["name"] for r in h["recents"]], ["a.pdf", "b.pdf"])
        self.assertEqual((h["recents"][0]["path"], h["current"]["doc_id"]), (str(pa), a))
        server.close(server.DocReq(doc=a))
        self.assertEqual(server.home()["current"]["doc_id"], b)
        good = pb.read_bytes()
        pb.unlink()
        self.assertEqual([r["name"] for r in server.home()["recents"]], ["a.pdf"])
        pb.write_bytes(good)                             # the disk is plugged in again
        self.assertEqual(len(server.home()["recents"]), 2)

    def test_at_most_twelve(self):
        for i in range(14):
            doc, _ = self.open("form", f"f{i}")
            server.close(server.DocReq(doc=doc))
        self.assertEqual([r["name"] for r in server.home()["recents"]], [f"f{i}.pdf" for i in range(13, 1, -1)])

    def test_unreadable_recents(self):
        self.data.mkdir()
        (self.data / "recents.json").write_text("not json")
        self.assertEqual(server.home()["recents"], [])
        self.open()
        self.assertEqual(len(server.home()["recents"]), 1)

    def test_failed_open_is_not_remembered(self):
        p = self.dir / "bad.pdf"
        p.write_text("no pdf")
        self.refused(422, server.open_doc, server.OpenReq(path=str(p)))
        self.assertEqual(server.home()["recents"], [])


class RevealAndPicker(Base):
    def test_only_files_we_wrote(self):
        doc, p = self.open()
        with mock.patch.object(server, "_reveal") as r:
            self.refused(403, server.reveal, server.RevealReq(path=str(p)))
            self.refused(403, server.reveal, server.RevealReq(path="/etc/passwd"))
            r.assert_not_called()
            self.edit(doc)
            out = server.save(server.SaveReq(doc=doc))["path"]
            self.assertEqual(server.reveal(server.RevealReq(path=out)), {"ok": True})
            r.assert_called_once_with(out)
            parts = server.split(server.SplitReq(doc=doc, ranges="1, 2-"))["parts"]
            server.reveal(server.RevealReq(path=parts[1]))

    def keep_logging(self):
        """uvicorn sets its loggers up when it starts; put them back for the tests after this one."""
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            lg = logging.getLogger(name)
            was = (lg.handlers[:], lg.level, lg.propagate)

            def back(lg=lg, was=was):
                lg.handlers[:], lg.propagate = was[0], was[2]
                lg.setLevel(was[1])
            self.addCleanup(back)

    def test_other_pages_refused(self):
        self.keep_logging()
        with origin_accept.serve() as port:
            for url, body in (("/draft/resume", {"id": "x"}), ("/draft/discard", {"id": "x"}),
                              ("/reveal", {"path": "/x"})):
                for h in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"}):
                    self.assertEqual(origin_accept.call(port, "POST", url, h, body)[0], 403, (url, h))
                ours = {"Origin": f"http://127.0.0.1:{port}"}
                want = 403 if url == "/reveal" else 404      # past the guard: unknown file / draft
                code, answer = origin_accept.call(port, "POST", url, ours, body)
                self.assertEqual(code, want, url)
                self.assertNotEqual(answer["detail"], server.FOREIGN, url)

    def test_native_picker_replaces_osascript(self):
        with mock.patch.object(server, "file_picker", mock.Mock(return_value="/a.pdf")) as f, \
                mock.patch("subprocess.run", side_effect=AssertionError("osascript")):
            self.assertEqual(server.pick_pdf(), "/a.pdf")
            f.assert_called_once()
            f.return_value = None
            self.assertIsNone(server.pick_file('{"public.image"}', "x"))


if __name__ == "__main__":
    unittest.main()
