"""Regression suite on synthetic PDFs (tests/synth.py): no
fonts of this machine, standard library unittest only. Calls the server's route
functions in this process; only test_origin goes through HTTP.

    python tests/run_regress.py            # py_compile first, then this
    python -m unittest discover tests -p "test_*.py"

Fonts: the tests put together their own font folder. By default it holds Droid
Sans Fallback (like a Mac with Office: the PDF's fonts are on this machine, the
engine writes with the full font); tests marked "subset only" use an empty one
(only the embedded subsets). Everything is written to temporary directories;
samples/ is not read or touched.
"""
import base64
import io
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import pymupdf as fitz  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fontTools.ttLib import TTFont  # noqa: E402

import origin_accept  # noqa: E402
import save_guard_accept  # noqa: E402
import synth  # noqa: E402
from pdf_rewrite import drafts, embedded, engine, overlay, server  # noqa: E402
from pdf_rewrite.compare import compare  # noqa: E402
from pdf_rewrite.fonts import LocalFontIndex, real_chars  # noqa: E402

SAVE_GUARD_STEPS = 30          # save_guard_accept.run: steps 1-28 with 10b, plus "no temporary files left"
ORIGIN_STEPS = 89              # origin_accept.run: 1-6b for each of 3 dialog routes, 7-20b, 21 x 6, 22-31 (30a-30zz), 32a-33d


def status(fn, *args):
    """(status code, body) the way a client would see it."""
    try:
        return 200, fn(*args)
    except HTTPException as ex:
        return ex.status_code, ex.detail


def bbox_of(compare_line: str) -> tuple[float, ...]:
    """The change box from a compare line: "page 0: changed, bbox(pt)=(x0, y0, x1, y1)"."""
    return tuple(float(v) for v in re.search(r"bbox\(pt\)=\(([^)]*)\)", compare_line).group(1).split(","))


class Regress(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        ok, why = synth.font_ok()
        if not ok:                        # run_regress checks first; this covers plain unittest runs
            raise RuntimeError(f"synthetic PDFs cannot be made: {why}")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name).resolve()          # /var -> /private/var on macOS
        cls.fonts = synth.font_dir(cls.tmp)
        cls.no_fonts = cls.tmp / "no-fonts"
        cls.no_fonts.mkdir()
        # Our font folder, not this machine's: also what the CLI subprocesses of
        # save_guard_accept see.
        cls._env = mock.patch.dict(os.environ, {"PDF_REWRITE_FONT_DIRS": str(cls.fonts)})
        cls._env.start()
        cls.src = {k: synth.make(cls.tmp, k) for k in synth.KINDS}

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        server._font_index = None
        cls._tmp.cleanup()

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=self.tmp))
        self.use_fonts(local=True)

    def tearDown(self):
        for s in list(server.SESSIONS.values()):
            s.close()
        server.SESSIONS.clear()

    def use_fonts(self, local: bool) -> None:
        """Before /open: the font folder the next sessions look in. The variable too:
        FontCache treats an empty index as none given and builds one from it."""
        d = str(self.fonts if local else self.no_fonts)
        os.environ["PDF_REWRITE_FONT_DIRS"] = d           # restored by setUpClass's patch.dict
        server._font_index = LocalFontIndex([d])

    # ------------------------------------------------------------ helpers ----

    def copy(self, kind: str, name: str = "") -> Path:
        p = self.dir / f"{name or kind}.pdf"
        shutil.copyfile(self.src[kind], p)
        return p

    def open(self, kind: str, name: str = "") -> tuple[str, Path]:
        p = self.copy(kind, name)
        return server.open_doc(server.OpenReq(path=str(p)))["doc_id"], p

    def run_of(self, doc: str, page: int, text: str) -> dict:
        runs = server.runs(doc, page)
        found = [r for r in runs if r["text"] == text]
        self.assertEqual(len(found), 1, f"{text!r} on page {page}: {[r['text'] for r in runs]}")
        return found[0]

    def replace(self, doc, page, run, text, **kw):
        return server.replace(server.ReplaceReq(doc=doc, page=page, bbox=run["bbox"], text=text, **kw))

    def check(self, doc, page, run, text):
        return server.check(server.RunReq(doc=doc, page=page, bbox=run["bbox"], text=text))

    def decide(self, sess, run, text):
        """/check's Decision for a run of page 0, unrounded."""
        runs = engine.list_runs(sess.base, 0)
        r = server._find(runs, run["bbox"])
        return sess.decide(sess.base, r, text, sess.cell(sess.base, r, runs))

    def save(self, doc, **kw) -> dict:
        s = server.save(server.SaveReq(doc=doc, overwrite=True, **kw))
        self.assertTrue(s["ok"], {k: s[k] for k in ("fonts_unchanged", "search", "compare", "overlays")})
        return s

    # -------------------------------------------------------------- cases ----

    def test_synth_deterministic(self):
        again = self.dir / "again"
        again.mkdir()
        for kind, path in self.src.items():
            self.assertEqual(synth.make(again, kind).read_bytes(), path.read_bytes(), kind)

    def test_compare_identity(self):
        t = str(self.src["table"])
        self.assertEqual(compare(t, t).changed, [])
        doc, p = self.open("table")
        self.replace(doc, 0, self.run_of(doc, 0, "素食鸡"), "牛肉丸")
        s = self.save(doc)
        self.assertEqual(compare(str(p), s["path"]).changed, [0])
        self.assertEqual(s["compare"]["changed_pages"], [0])

    def test_replace_undo_reedit(self):
        doc, _ = self.open("table")
        cell = self.run_of(doc, 0, "素食鸡")
        self.assertEqual(self.replace(doc, 0, cell, "牛肉丸")["edits"], 1)
        u = server.undo(server.DocReq(doc=doc))
        self.assertEqual(u["edits"], 0)
        cell = self.run_of(doc, 0, "素食鸡")              # back, at the same place
        self.replace(doc, 0, cell, "牛肉丸")
        new = self.run_of(doc, 0, "牛肉丸")
        self.assertTrue(new["edited"])
        self.replace(doc, 0, new, "素食鸡")                 # edited back to the original text
        self.assertEqual(self.run_of(doc, 0, "素食鸡")["text"], "素食鸡")
        s = self.save(doc)
        self.assertTrue(s["fonts_unchanged"])
        self.assertTrue(s["search"]["ok"])
        self.assertEqual(s["search"]["checked"], 1)

    def test_one_em_per_char(self):
        """牛肉丸 over 素食鸡: one character per em, written with the local full font
        and (subset only) with the embedded subset."""
        for local in (True, False):
            with self.subTest(local=local):
                self.use_fonts(local)
                doc, _ = self.open("table", f"em-{local}")
                cell = self.run_of(doc, 0, "素食鸡")
                c = self.check(doc, 0, cell, "牛肉丸")
                self.assertEqual(c["new_width"], 3 * synth.SIZE)
                self.assertEqual({p["source"] for p in c["pieces"]}, {"local" if local else "subset"})
                self.replace(doc, 0, cell, "牛肉丸")
                self.assertAlmostEqual(self.run_of(doc, 0, "牛肉丸")["width"], 3 * synth.SIZE, delta=0.01)

    def test_d4_block(self):
        doc, _ = self.open("table")
        cell = self.run_of(doc, 0, "素食鸡")
        ten = "素食鸡块牛肉丸鸭肉块"                       # every glyph in the subset: only the width check can refuse it
        c = self.check(doc, 0, cell, ten)
        self.assertTrue(c["ok"])
        self.assertFalse(c["fits"], c)
        code, detail = status(self.replace, doc, 0, cell, ten)
        self.assertEqual(code, 409)
        self.assertIn("放不下", detail)
        self.assertTrue(self.check(doc, 0, cell, "素食鸡块")["fits"])
        # Outside the table the available width runs to the right margin: appending fits.
        line = self.run_of(doc, 1, synth.LONG_LINE[2])
        c = self.check(doc, 1, line, synth.LONG_LINE[2] + "，鸭肉 1 箱")
        self.assertTrue(c["fits"] and c["available_width"] > line["width"] + 50, c)
        self.assertEqual(server.SESSIONS[doc].ops, [])

    def test_d3_block(self):
        # Subset only: a character the subset lacks is refused.
        self.use_fonts(local=False)
        doc, _ = self.open("table", "subset-only")
        cell = self.run_of(doc, 0, "素食鸡")
        c = self.check(doc, 0, cell, "素食" + synth.ABSENT)
        self.assertFalse(c["ok"])
        self.assertIn(synth.ABSENT, [ch for p in c["pieces"] for ch in p["missing"]])
        code, detail = status(self.replace, doc, 0, cell, "素食" + synth.ABSENT)
        self.assertEqual((code, detail[:3]), (409, "缺字体"))
        # With the local full font it is written, and found by search.
        self.use_fonts(local=True)
        doc, _ = self.open("table", "local")
        cell = self.run_of(doc, 0, "素食鸡")
        c = self.check(doc, 0, cell, "素食" + synth.ABSENT)
        self.assertTrue(c["ok"], c)
        self.assertEqual([p["source"] for p in c["pieces"]], ["local"])
        self.replace(doc, 0, cell, "素食" + synth.ABSENT)
        self.assertEqual(self.save(doc)["search"]["checked"], 1)
        # A character neither has: refused (check_local), not written as an empty box.
        c = self.check(doc, 0, self.run_of(doc, 0, "乌鸡蛋"), "乌鸡" + synth.NOWHERE)
        self.assertFalse(c["ok"], c)
        self.assertEqual([(p["text"], p["source"]) for p in c["pieces"]], [(synth.NOWHERE, "none")])
        code, detail = status(self.replace, doc, 0, self.run_of(doc, 0, "乌鸡蛋"), "乌鸡" + synth.NOWHERE)
        self.assertEqual((code, detail[:3]), (409, "缺字体"))

    def test_char_diff(self):
        doc, p = self.open("table")
        date = self.run_of(doc, 0, "2026-10-09")
        # The table rule at y=140 runs through the date's text box: a redaction that
        # erased line art would cut it, and the zero-pixel checks below would see it.
        x0, y0, x1, y1 = date["bbox"]
        self.assertTrue(any(r[1] == r[3] and y0 < r[1] < y1 and r[0] <= x0 and r[2] >= x1
                            for r in engine.page_rules(fitz.open(str(p))[0])))
        c = self.check(doc, 0, date, "2026-10-09")
        self.assertEqual((c["delta"], c["kept"]), (0, len("2026-10-09")))
        # Unrounded (/check rounds to 0.01): nothing changed must mean exactly nothing moved.
        sess = server.SESSIONS[doc]
        same = self.decide(sess, date, "2026-10-09")
        self.assertEqual(same.delta, 0)
        # Last digit changed: the new 0 is measured from the font, the old 9 from the PDF's
        # positions; the two may differ by a rounding error (known limitation, 0.0024 pt
        # here), never more than 0.01 pt.
        d = self.decide(sess, date, "2026-10-10")
        self.assertLessEqual(abs(d.delta), 0.01)
        self.assertLessEqual(abs(d.glyphs[-1].x - same.glyphs[-1].x), 0.01)
        self.assertEqual([(g.x, g.y) for g in d.glyphs[:-2]], [(g.x, g.y) for g in same.glyphs[:-2]])
        self.replace(doc, 0, date, "2026-10-09")            # nothing changed: rewritten in place
        s = self.save(doc)
        self.assertEqual(compare(str(p), s["path"], dpi=200, threshold=0).changed, [])
        server.undo(server.DocReq(doc=doc))
        self.replace(doc, 0, date, "2026-10-10")
        s = self.save(doc)
        cmp = compare(str(p), s["path"], dpi=200)
        self.assertEqual(cmp.changed, [0])
        x0 = bbox_of(cmp.lines[0])[0]
        char = date["width"] / len("2026-10-09")
        self.assertGreater(x0, date["bbox"][0] + 6 * char, cmp.lines)   # only the last two digits moved

    def test_tounicode_shared_glyph(self):
        """₩ (U+20A9) and ￦ (U+FFE6) are one glyph in Droid: whichever one is written
        must be what search and copy see (the ToUnicode fix)."""
        for ch in ("₩", "￦"):
            with self.subTest(ch=ch):
                doc, _ = self.open("table", f"won-{ord(ch):x}")
                self.replace(doc, 0, self.run_of(doc, 0, "备注 ₩5"), f"备注 {ch}6")
                s = self.save(doc)
                self.assertEqual(s["search"]["checked"], 1)
                with fitz.open(s["path"]) as out:
                    self.assertIn(f"备注 {ch}6", out[0].get_text())

    def test_quartz(self):
        """Subset only, macOS-like file: bare CFF with TJ kerning, Tz, fake bold, two
        subsets of one font under one name."""
        self.use_fonts(local=False)
        doc, p = self.open("quartz")
        lines = {k: self.run_of(doc, 0, t) for k, (_, t) in synth.QUARTZ.items()}
        for k, r in lines.items():                         # rewritten unchanged: not a pixel moves
            self.replace(doc, 0, r, r["text"])
        s = self.save(doc)
        self.assertEqual(compare(str(p), s["path"], dpi=200).lines, [])
        for _ in lines:
            server.undo(server.DocReq(doc=doc))
        sess = server.SESSIONS[doc]
        # TJ kerning: the kept characters keep their kerned positions.
        kern = lines["kern"]
        run = engine.run_after(sess.base, server._find(engine.list_runs(sess.base, 0), kern["bbox"]))
        d = self.decide(sess, kern, "Wave To 2020")
        old = [o for sp in run.spans for _, o, _ in sp.chars]
        self.assertEqual([(g.x, g.y) for g in d.glyphs[:-1]], [tuple(o) for o in old[:-1]])
        self.assertTrue(d.ok)
        # 鸭 is only in the second subset of the same name: written from that one.
        c = self.check(doc, 0, lines["bold"], "描边鸭体")
        self.assertTrue(c["ok"], c)
        self.replace(doc, 0, lines["bold"], "描边鸭体")
        self.replace(doc, 0, lines["tz"], "素食鸭 80%")
        self.replace(doc, 0, kern, "Wave To 2020")
        after = {r.text: r for r in engine.list_runs(sess.base, 0)}
        self.assertTrue(all(abs(st - 0.4) < 1e-6 for st in after["描边鸭体"].spans[0].strokes),
                        after["描边鸭体"].spans[0].strokes)                   # fake bold kept, 0.4 wide
        self.assertTrue(all(abs(sp.hscale - 0.8) < 0.001 for sp in after["素食鸭 80%"].spans))   # Tz 80 kept
        s = self.save(doc)
        self.assertEqual((s["search"]["checked"], s["fonts_unchanged"]), (3, True))

    def test_verify_search(self):
        doc, _ = self.open("table")
        cell = self.run_of(doc, 0, "素食鸡")
        r = self.replace(doc, 0, cell, "牛肉丸")
        s = self.save(doc)
        right = engine.TextEdit(0, "牛肉丸", tuple(r["bbox"]))
        self.assertEqual(engine.verify_search(s["path"], [right]), [])
        wrong = [engine.TextEdit(0, "素食鸡", tuple(r["bbox"])),            # no longer there
                 engine.TextEdit(0, "乌鸡蛋", tuple(r["bbox"]))]            # there, but elsewhere
        self.assertEqual(len(engine.verify_search(s["path"], wrong)), 2)
        # /save reports a failed search as not ok (the file stays for inspection).
        with mock.patch.object(engine, "verify_search", lambda *_a, **_k: ["forced"]):
            s = server.save(server.SaveReq(doc=doc, overwrite=True))
        self.assertFalse(s["ok"])
        self.assertEqual(s["search"]["failures"], ["forced"])
        self.assertTrue(Path(s["path"]).exists())

    def open_renamed(self, kind: str, *names: str) -> tuple[str, Path]:
        """Open a copy of the longname / collide file with its fonts' /BaseFont set
        to names (in the order the fonts first appear; collide: 素食鸡's, 乌鸡蛋's)."""
        p = self.copy(kind, "renamed")
        d = fitz.open(p)
        order: list[str] = []
        for x in range(1, d.xref_length()):
            k, old = d.xref_get_key(x, "BaseFont")
            if k == "name":
                key = old.split("+", 1)[-1]
                if key not in order:
                    order.append(key)
                d.xref_set_key(x, "BaseFont", "/" + names[order.index(key)].replace(" ", "#20"))
        d.save(p.with_name("renamed2.pdf"))
        d.close()
        return server.open_doc(server.OpenReq(path=str(p.with_name("renamed2.pdf"))))["doc_id"], p

    def span_fonts(self, doc: str) -> set[str]:
        """The names MuPDF itself reports, straight from rawdict."""
        page = server.SESSIONS[doc].base[0]
        return {sp["font"] for b in page.get_text("rawdict")["blocks"] for ln in b.get("lines", [])
                for sp in ln["spans"]}

    def add_at(self, doc: str, cell: dict, text: str) -> server.AddReq:
        """Text added just below the cell, copying its look."""
        return server.AddReq(doc=doc, page=0, x=cell["bbox"][0], y=cell["bbox"][3] + 60, text=text,
                             style_bbox=cell["bbox"])

    def assert_refused(self, doc: str, cell: dict, both: list[str]) -> None:
        """Every route refuses this run, naming every font the cut name could be."""
        def names_all(msg):
            return all(n in msg for n in both) and "不猜" in msg
        for new in ("牛肉丸", cell["text"]):                     # unchanged text too
            c = self.check(doc, 0, cell, new)
            self.assertFalse(c["ok"], c)
            self.assertEqual(len(c["errors"]), 1, c)
            self.assertTrue(names_all(c["errors"][0]), c["errors"])
            self.assertTrue(all(p["error"] for p in c["pieces"]), c)
        code, detail = status(self.replace, doc, 0, cell, "牛肉丸")
        self.assertEqual(code, 409)
        self.assertTrue(names_all(detail), detail)
        # adding text in this run's look (the live copy is in memory: doc.name == "pdf")
        a = server.add_check(self.add_at(doc, cell, "牛肉丸"))
        self.assertFalse(a["ok"], a)
        self.assertTrue(names_all(a["errors"][0]), a)
        code, detail = status(server.add, self.add_at(doc, cell, "牛肉丸"))
        self.assertEqual(code, 409)
        self.assertTrue(names_all(detail), detail)
        hits = [h for h in server.find(server.FindReq(doc=doc, query=cell["text"][-1], replacement="鸭"))["hits"]
                if h["bbox"] == cell["bbox"]]
        self.assertEqual([h["status"] for h in hits], ["missing_font"])
        self.assertTrue(names_all(hits[0]["errors"][0]), hits)
        code, detail = status(server.find_preview, server.FindPreviewReq(
            doc=doc, query=cell["text"][-1], replacement="鸭", page=0, bbox=cell["bbox"],
            start=hits[0]["start"], end=hits[0]["end"]))
        self.assertEqual(code, 409)
        self.assertTrue(names_all(detail), detail)
        self.assertEqual(server.SESSIONS[doc].ops, [])           # nothing applied

    def assert_writable(self, doc: str, cell: dict, new: str, full: str) -> None:
        """The run carries the full name, and every route takes it."""
        self.assertEqual(cell["fonts"], [full])
        self.assertIn(full, server.SESSIONS[doc].cache.subset)
        c = self.check(doc, 0, cell, new)
        self.assertTrue(c["ok"], c)
        self.assertEqual(c["errors"], [])
        a = server.add_check(self.add_at(doc, cell, new))
        self.assertTrue(a["ok"], a)
        self.assertEqual({p["font"] for p in a["pieces"]}, {full})
        hits = [h for h in server.find(server.FindReq(doc=doc, query=cell["text"][0], replacement=new[0]))["hits"]
                if h["bbox"] == cell["bbox"]]
        self.assertEqual([h["status"] for h in hits], ["ok"], hits)
        pv = server.find_preview(server.FindPreviewReq(
            doc=doc, query=cell["text"][0], replacement=new[0], page=0, bbox=cell["bbox"],
            start=hits[0]["start"], end=hits[0]["end"]))
        self.assertTrue(pv["after_png_b64"])

    def test_long_font_name(self):
        """MuPDF keeps 31 bytes of the /BaseFont, subset tag included, then drops
        the tag: "AAAAAE+Droid Sans Fallback Regular" comes back as "Droid Sans
        Fallback Regu". One font has that name, so list_runs maps it back. Hits
        real fonts: SourceHanSerifSC-SemiBold, HelveticaNeue-CondensedBold,
        MyriadPro-BoldCondensedIt."""
        doc, _ = self.open("longname")
        self.assertEqual(self.span_fonts(doc), {"Droid Sans Fallback Regu"})
        self.assertEqual(engine.mupdf_name("AAAAAE+Droid Sans Fallback Regular"), "Droid Sans Fallback Regu")
        cell = self.run_of(doc, 0, "素食鸡")
        self.assert_writable(doc, cell, "牛肉丸", "Droid Sans Fallback Regular")
        server.add(self.add_at(doc, cell, "牛肉丸"))
        self.replace(doc, 0, cell, "牛肉丸")
        s = self.save(doc)
        self.assertEqual((s["search"]["checked"], s["fonts_unchanged"]), (2, True))
        self.assertEqual(s["compare"]["changed_pages"], [0])

    def test_long_font_name_untagged(self):
        """An untagged name over 31 bytes loses its end (MuPDF keeps 31 bytes)."""
        full = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"                # 36
        doc, _ = self.open_renamed("longname", full)
        self.assertEqual(self.span_fonts(doc), {full[:31]})
        self.assertEqual(engine.mupdf_name(full), full[:31])
        self.assert_writable(doc, self.run_of(doc, 0, "素食鸡"), "牛肉丸", full)

    def test_long_font_name_collision(self):
        """Two fonts MuPDF cuts to the same name: no alias, nothing guessed. The run
        keeps the cut name and every change to it, even none, is refused with an
        error naming both fonts."""
        doc, p = self.open("collide")
        both = ["Droid Sans Fallback Regular", "Droid Sans Fallback Regular Alt"]
        self.assertEqual(self.span_fonts(doc), {"Droid Sans Fallback Regu"})
        self.assertEqual(server.SESSIONS[doc].cache.ambiguous, {"Droid Sans Fallback Regu": both})
        for text in ("素食鸡", "乌鸡蛋"):
            cell = self.run_of(doc, 0, text)
            self.assertEqual(cell["fonts"], ["Droid Sans Fallback Regu"])
            self.assert_refused(doc, cell, both)
        # the CLI refuses too, naming both, and writes nothing
        r = subprocess.run([sys.executable, "-m", "pdf_rewrite.cli", "replace", str(p), "--page", "0",
                            "--run", "0", "--text", "牛肉丸", "--yes"],
                           cwd=HERE.parent, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        out = r.stdout + r.stderr
        self.assertTrue(all(n in out for n in both), out)
        self.assertIn("new=n/a", out)
        self.assertNotIn("subset lacks", out)
        self.assertFalse(engine.output_path(str(p)).exists())

    def test_long_font_name_no_false_collision(self):
        """Untagged HelveticaNeue-CondensedBold (27 bytes, kept whole) and tagged
        AAAAAF+HelveticaNeue-CondensedBlack (cut to HelveticaNeue-CondensedB) share
        their first 24 characters but not MuPDF's name: no collision, both writable."""
        doc, _ = self.open_renamed("collide", "HelveticaNeue-CondensedBold", "AAAAAF+HelveticaNeue-CondensedBlack")
        self.assertEqual(self.span_fonts(doc), {"HelveticaNeue-CondensedBold", "HelveticaNeue-CondensedB"})
        self.assertEqual(server.SESSIONS[doc].cache.ambiguous, {})
        self.assert_writable(doc, self.run_of(doc, 0, "素食鸡"), "鸡食素", "HelveticaNeue-CondensedBold")
        self.assert_writable(doc, self.run_of(doc, 0, "乌鸡蛋"), "蛋鸡乌", "HelveticaNeue-CondensedBlack")

    def test_long_font_name_collision_by_rule(self):
        """Collisions follow MuPDF's rule, not a character count: an untagged font
        named exactly HelveticaNeue-CondensedB, and two untagged names over 31
        bytes that share their first 31."""
        doc, _ = self.open_renamed("collide", "HelveticaNeue-CondensedB", "AAAAAF+HelveticaNeue-CondensedBlack")
        both = ["HelveticaNeue-CondensedB", "HelveticaNeue-CondensedBlack"]
        self.assertEqual(server.SESSIONS[doc].cache.ambiguous, {"HelveticaNeue-CondensedB": both})
        self.assert_refused(doc, self.run_of(doc, 0, "素食鸡"), both)
        server.SESSIONS.pop(doc).close()
        a, b = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdeXYZ"
        doc, _ = self.open_renamed("collide", a, b)
        self.assertEqual(server.SESSIONS[doc].cache.ambiguous, {a[:31]: sorted([a, b])})
        self.assert_refused(doc, self.run_of(doc, 0, "乌鸡蛋"), [a, b])

    def test_cut_names(self):
        """MuPDF's name: 31 latin-1 bytes of the /BaseFont, tag included, then the
        tag dropped. Subsets of one font under different tags are one font."""
        self.assertEqual(engine.mupdf_name("/AAAAAE+MyriadPro-BoldCondensedIt"), "MyriadPro-BoldCondensedI")
        self.assertEqual(engine.mupdf_name("MyriadPro-BoldCondensedIt"), "MyriadPro-BoldCondensedIt")
        self.assertEqual(engine.mupdf_name("Café-ABCDEFGHIJKLMNOPQRSTUVWXYZab"), "Café-ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        self.assertEqual(engine.cut_names({"AAAAAE+MyriadPro-BoldCondensedIt", "BBBBBB+MyriadPro-BoldCondensedIt",
                                           "MyriadPro-Bold"}),
                         {"MyriadPro-BoldCondensedI": ["MyriadPro-BoldCondensedIt"],
                          "MyriadPro-Bold": ["MyriadPro-Bold"]})

    def test_subset_only_space(self):
        """With no local font, a cell with a space is edited with the PDF's own subset."""
        self.use_fonts(local=False)
        doc, _ = self.open("table")
        cell = self.run_of(doc, 0, "鸡腿 x2")
        self.assertTrue(self.check(doc, 0, cell, "鸡腿 x3")["ok"])

    def zero_widths(self, path: Path) -> None:
        """Zero every advance width in the embedded fonts, as Word does (it keeps
        the widths only in the PDF's /W or /Widths)."""
        with fitz.open(str(path)) as d:
            for xref in {f[0] for page in d for f in page.get_fonts()}:
                desc = d.xref_get_key(xref, "DescendantFonts")
                owner = int(re.search(r"(\d+) 0 R", desc[1])[1]) if desc[0] == "array" else xref
                fd = int(d.xref_get_key(owner, "FontDescriptor")[1].split()[0])
                ff = int(d.xref_get_key(fd, "FontFile2")[1].split()[0])
                tt = TTFont(io.BytesIO(d.xref_stream(ff)))
                tt["hmtx"].metrics = {g: (0, lsb) for g, (_, lsb) in tt["hmtx"].metrics.items()}
                buf = io.BytesIO()
                tt.save(buf)
                d.update_stream(ff, buf.getvalue())
            d.save(str(path) + ".tmp")
        os.replace(str(path) + ".tmp", path)

    def test_subset_only_zeroed_widths(self):
        """No local font and a subset whose widths Word zeroed: the new text gets the
        PDF's widths, so it can be found, saved and edited a second time."""
        self.use_fonts(local=False)
        p = self.copy("table")
        self.zero_widths(p)
        doc = server.open_doc(server.OpenReq(path=str(p)))["doc_id"]
        cell = self.run_of(doc, 0, "鸡腿 x2")
        for new in ("鸡 腿 x20", "鸡腿 x2"):
            server.replace(server.ReplaceReq(doc=doc, page=0, bbox=cell["bbox"], text=new))
            width, cell = cell["bbox"][2] - cell["bbox"][0], self.run_of(doc, 0, new)
        self.assertAlmostEqual(cell["bbox"][2] - cell["bbox"][0], 36.4, delta=0.2)   # back to the original width
        saved = server.save(server.SaveReq(doc=doc))
        self.assertTrue(saved["ok"], saved)

    def test_subset_only_space_named_tab(self):
        """macOS ("Save as PDF") calls the space U+0009 in ToUnicode: with no local
        font, a line with a space can still be edited, saved and found."""
        self.use_fonts(local=False)
        p = self.copy("quartz")
        with fitz.open(str(p)) as d:
            hit = 0
            for f in d[0].get_fonts():
                tu = int(d.xref_get_key(f[0], "ToUnicode")[1].split()[0])
                old = d.xref_stream(tu)
                hit += b"<0020>" in old
                d.update_stream(tu, old.replace(b"<0020>", b"<0009>"))
            self.assertGreaterEqual(hit, 2)
            d.save(str(p) + ".tmp")
        os.replace(str(p) + ".tmp", p)
        doc = server.open_doc(server.OpenReq(path=str(p)))["doc_id"]
        for old, new in (("素食鸡 80%", "素 食鸡 88%"), ("Wave To 2026", "Wave To 2020")):
            self.replace(doc, 0, self.run_of(doc, 0, old), new)
            self.run_of(doc, 0, new)
        self.assertEqual(self.save(doc)["search"]["checked"], 2)

    def test_pdf_widths_simple_font(self):
        """/Widths of a one-byte font (Word's Latin fonts) fill zeroed advances;
        widths the font still has are left alone."""
        p = self.dir / "simple.pdf"
        with fitz.open() as d:
            page = d.new_page()
            page.insert_font("F1", fontfile=str(next(iter(sorted(self.fonts.iterdir())))), set_simple=True)
            page.insert_text((72, 72), "x2 -", fontname="F1")
            d.save(str(p))
        with fitz.open(str(p)) as d:
            xref = d[0].get_fonts()[0][0]
            buf = d.extract_font(xref)[3]
            self.assertEqual(d.xref_get_key(xref, "Subtype")[1], "/TrueType")
            self.assertIs(embedded.with_pdf_widths(d, xref, buf), buf)
            want = fitz.Font(fontbuffer=buf)
        self.zero_widths(p)
        with fitz.open(str(p)) as d:
            xref = d[0].get_fonts()[0][0]
            buf = d.extract_font(xref)[3]
            self.assertNotIn(" ", real_chars(buf))                  # width unknown: not usable
            new = embedded.with_pdf_widths(d, xref, buf)
            self.assertIn(" ", real_chars(new))
            got = fitz.Font(fontbuffer=new)
            for ch in "x2 -":
                self.assertAlmostEqual(got.glyph_advance(ord(ch)), want.glyph_advance(ord(ch)), delta=0.002)

    def test_text_color_kept(self):
        """An edited coloured cell keeps its fill colour, channel by channel (a swap of
        red and blue must show: the three channels differ)."""
        pno, _, _, text, rgb = synth.COLOR_RUN
        want = tuple(round(v * 255) for v in rgb)
        self.assertEqual(len(set(want)), 3)

        def colours(path, bbox):
            """8-bit fill colour of every character drawn inside bbox, from the content stream."""
            r = fitz.Rect(bbox) + (-1, -1, 1, 1)
            with fitz.open(str(path)) as d:
                return [tuple(round(v * 255) for v in span["color"]) for span in d[pno].get_texttrace()
                        for c in span["chars"] if c[0] > 32 and fitz.Point(c[2]) in r]

        doc, p = self.open("table")
        cell = self.run_of(doc, pno, text)
        self.assertEqual(colours(p, cell["bbox"]), [want] * len(text.replace(" ", "")))
        new = text[:-1] + "5"                              # one new character, the rest kept
        r = self.replace(doc, pno, cell, new)
        s = self.save(doc)
        self.assertEqual(colours(s["path"], r["bbox"]), [want] * len(new.replace(" ", "")))
        self.assertEqual(self.run_of(doc, pno, new)["text"], new)

    def test_rotated(self):
        doc, p = self.open("rotated")
        rot = [r for r in server.runs(doc, 0) if r["angle"] in (90, 270)]
        self.assertEqual(sorted(r["angle"] for r in rot), [90, 270])
        for r in rot:
            self.replace(doc, 0, r, "素食鸡")
        after = {r["angle"]: r["text"] for r in server.runs(doc, 0) if r["angle"] in (90, 270)}
        self.assertEqual(after, {90: "素食鸡", 270: "素食鸡"})
        s = self.save(doc)
        self.assertEqual(s["compare"]["changed_pages"], [0])
        self.assertEqual(s["search"]["checked"], 2)

    def test_form(self):
        doc, _ = self.open("form")
        fs = {f["name"]: f for f in server.fields(doc, 0)}
        self.assertEqual(set(fs), {"name", "paid", "city"})
        want = {"name": "Alice", "paid": True, "city": "Shanghai"}
        for name, value in want.items():
            server.fill(server.FieldReq(doc=doc, page=0, name=name, rect=fs[name]["rect"], value=value))
        s = self.save(doc)
        self.assertEqual(s["overlays"]["failures"], [])
        self.assertEqual(s["overlays"]["checked"], 3)
        out = fitz.open(s["path"])
        try:
            got = {f.name: f.value for f in overlay.list_fields(out, 0)}
        finally:
            out.close()
        self.assertEqual(got, want)

    def test_pages(self):
        doc, p = self.open("table")
        self.replace(doc, 0, self.run_of(doc, 0, "素食鸡"), "牛肉丸")
        server.pages_delete(server.PagesReq(doc=doc, positions=[1]))                  # [0, 2]
        server.pages_rotate(server.RotateReq(doc=doc, positions=[0], degrees=90))
        server.pages_move(server.MoveReq(doc=doc, order=[1, 0]))                      # [2, 0]
        lay = server.pages_insert(server.InsertReq(doc=doc, at=1))["layout"]           # [2, blank, 0]
        self.assertEqual([(x["src"], x["page"], x["rotate"]) for x in lay],
                         [("orig", 2, 0), ("blank", 0, 0), ("orig", 0, 90)])
        s = self.save(doc)
        self.assertEqual(s["pages"], 3)
        self.assertEqual(s["compare"]["changed_pages"], [2])
        orig, out = fitz.open(str(p)), fitz.open(s["path"])
        try:
            self.assertEqual(out[0].get_text(), orig[2].get_text())
            self.assertEqual(out[1].get_text().strip(), "")
            self.assertIn("牛肉丸", out[2].get_text())
            self.assertEqual(out[2].rotation, 90)
        finally:
            orig.close()
            out.close()
        sp = server.split(server.SplitReq(doc=doc, ranges="1-1, 2-", overwrite=True))
        self.assertTrue(sp["ok"] and sp["split"]["done"], sp["split"])
        counts = []
        for part in sp["parts"]:
            with fitz.open(part) as d:
                counts.append(d.page_count)
        self.assertEqual(counts, [1, 2])

    def test_find_replace(self):
        doc, p = self.open("table")
        q = {"doc": doc, "query": "鸡", "replacement": "鸭"}
        hits = server.find(server.FindReq(**q))["hits"]
        self.assertGreaterEqual(len(hits), 8)
        self.assertEqual({h["page"] for h in hits}, {0, 1, 2})
        self.assertTrue(all(h["status"] == "ok" and h["together_fits"] for h in hits), hits)
        refs = [server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")}) for h in hits]
        r = server.find_replace(server.FindApplyReq(**q, hits=refs))
        self.assertEqual((r["applied"], r["skipped"]), (len(hits), []))
        self.assertEqual(server.find(server.FindReq(**q))["hits"], [])
        s = self.save(doc)
        self.assertEqual(s["compare"]["changed_pages"], [0, 1, 2])
        u = server.undo(server.DocReq(doc=doc))                  # one undo takes the whole batch
        self.assertEqual((u["edits"], u["undone"]["count"]), (0, r["cells"]))
        self.assertEqual(len(server.find(server.FindReq(**q))["hits"]), len(hits))
        # The 鸡鸡 cell: one 鸡 -> 鸡肉 fits, both together do not.
        longer = server.find(server.FindReq(doc=doc, query="鸡", replacement="鸡肉"))["hits"]
        cell = self.run_of(doc, 0, "鸡鸡")
        two = [h for h in longer if h["page"] == 0 and h["bbox"] == cell["bbox"]]
        self.assertEqual(len(two), 2)
        self.assertTrue(all(h["status"] == "ok" and h["together_fits"] is False for h in two), two)

    # --------------------------------------------- alignment (right, centred) ----

    ALIGN_COLS = (100, 170, 240, 300)           # rules across the writing direction (u)
    PAD = 4                                      # the cells' padding

    def align_table(self, cells, angle=0, extra="", cols=ALIGN_COLS, name="align"):
        """A ruled table written at `angle`. cells: (row, column, align, text). In the
        table's own frame: u along the writing, one row every 30pt. Returns the open doc."""
        font = fitz.Font("cjk")
        rows, rules = [], []
        for r in sorted({c[0] for c in cells}):
            v = 200 + 30 * r
            for u in cols:
                rules.append({0: (u, v - 18, u, v + 12), 90: (v - 18, 700 - u, v + 12, 700 - u),
                              270: (v - 12, u, v + 18, u)}[angle])
        for r, c, align, text in cells:
            v, (a, b) = 200 + 30 * r, (cols[c], cols[c + 1])
            w = font.text_length(text, fontsize=synth.SIZE)
            u = {"left": a + self.PAD, "right": b - self.PAD - w, "center": (a + b - w) / 2}.get(align, align)
            rows.append({0: (u, v), 90: (v, 700 - u), 270: (v, u)}[angle] + (text, angle))
        p = synth.lines(self.dir / f"{name}-{angle}.pdf", rows, "0123456789" + extra, rules=rules)
        return server.open_doc(server.OpenReq(path=str(p), fresh=True))["doc_id"]

    def ends(self, run, angle=0) -> tuple[float, float]:
        """Where a run starts and ends along the writing direction, in the table's frame."""
        x0, y0, x1, y1 = run["bbox"]
        return {0: (x0, x1), 90: (700 - y1, 700 - y0), 270: (y0, y1)}[angle]

    def assertEnds(self, doc, text, angle, start=None, end=None, middle=None):
        a, b = self.ends(self.run_of(doc, 0, text), angle)
        for got, want in ((a, start), (b, end), ((a + b) / 2, middle)):
            if want is not None:
                self.assertAlmostEqual(got, want, delta=0.1, msg=f"{text} {angle}")

    def test_align_right(self):
        """A right-aligned number keeps its right edge, longer or shorter, on any page direction."""
        for angle in (0, 90, 270):
            with self.subTest(angle=angle):
                doc = self.align_table([(0, 0, "left", "数量"), (0, 1, "right", "35"), (0, 2, "center", "箱"),
                                        (1, 1, "right", "1290")], angle, "数量箱")
                end = self.ends(self.run_of(doc, 0, "35"), angle)[1]
                old = "35"
                for new in ("108", "7", "123456", "35"):        # each a re-edit of the last
                    run = self.run_of(doc, 0, old)
                    self.assertTrue(self.check(doc, 0, run, new)["fits"], (old, new))
                    self.replace(doc, 0, run, new)
                    self.assertEnds(doc, new, angle, end=end)
                    old = new
                self.replace(doc, 0, self.run_of(doc, 0, "35"), "7")
                self.assertEnds(self.reopened(doc), "7", angle, end=end)

    def test_align_center(self):
        for angle in (0, 90, 270):
            with self.subTest(angle=angle):
                doc = self.align_table([(0, 0, "left", "数量"), (0, 1, "center", "35"), (1, 1, "center", "2468")],
                                       angle, "数量")
                old = "35"
                for new in ("10800", "7", "35"):
                    self.replace(doc, 0, self.run_of(doc, 0, old), new)
                    self.assertEnds(doc, new, angle, middle=205)
                    old = new
                self.save(doc)
                run = self.run_of(doc, 0, "35")
                self.assertFalse(self.check(doc, 0, run, "1" * 14)["fits"])
                self.assertEqual(status(self.replace, doc, 0, run, "1" * 14)[0], 409)

    def test_align_center_alone(self):
        """One centred cell, no other line: nothing shows it, so it goes from its left end."""
        for angle in (0, 90, 270):
            with self.subTest(angle=angle):
                doc = self.align_table([(0, 1, "center", "35")], angle)
                start = self.ends(self.run_of(doc, 0, "35"), angle)[0]
                old = "35"
                for new in ("7", "108", "35"):
                    self.replace(doc, 0, self.run_of(doc, 0, old), new)
                    self.assertEnds(doc, new, angle, start=start)
                    old = new

    def test_align_left_unchanged(self):
        """Left-aligned text, also an indented one that ends near the right rule while the
        column shows it is left-aligned, keeps its start and today's width."""
        doc = self.align_table([(0, 0, "left", "35"), (0, 1, 190, "12345678"), (1, 1, 190, "12"), (2, 1, 190, "77")])
        for text, new, room in (("35", "108", 170 - 2 - 104), ("12345678", "1234567", 240 - 2 - 190)):
            run = self.run_of(doc, 0, text)
            start = self.ends(run)[0]
            self.assertAlmostEqual(run["available_width"], max(room, run["width"]), delta=0.1)
            self.assertEqual(self.check(doc, 0, run, "8" * 20)["fits"], False)
            self.replace(doc, 0, run, new)
            self.assertEnds(doc, new, 0, start=start)

    def test_align_unknown_unchanged(self):
        """No rules, or a cell the text fills: nothing says how it is aligned, so it grows right."""
        p = synth.lines(self.dir / "norules.pdf", [(200, 200, "35", 0)], "0123456789")
        doc = server.open_doc(server.OpenReq(path=str(p)))["doc_id"]
        start = self.ends(self.run_of(doc, 0, "35"))[0]
        self.replace(doc, 0, self.run_of(doc, 0, "35"), "108")
        self.assertEnds(doc, "108", 0, start=start)
        full = "1" * 10
        w = fitz.Font("cjk").text_length(full, fontsize=synth.SIZE)
        doc = self.align_table([(0, 0, "left", full)], cols=(100, 100 + w + 6), name="full")
        start = self.ends(self.run_of(doc, 0, full))[0]
        self.replace(doc, 0, self.run_of(doc, 0, full), "111")
        self.assertEnds(doc, "111", 0, start=start)

    def test_align_too_wide(self):
        """Still refused when the left rule, or text on the left in the same cell, is in the way."""
        for angle in (0, 90, 270):
            with self.subTest(angle=angle):
                doc = self.align_table([(0, 1, "right", "35"), (1, 1, "left", "箱箱箱"), (1, 1, "right", "46"),
                                        (2, 1, "right", "1290")], angle, "箱")
                digit = fitz.Font("cjk").text_length("0", fontsize=synth.SIZE)
                for text, room in (("35", 70 - self.PAD - 2),
                                   ("46", 70 - 2 * self.PAD - 3 * synth.SIZE - 0.81 * synth.SIZE - 0.5)):
                    run = self.run_of(doc, 0, text)
                    self.assertAlmostEqual(run["available_width"], room, delta=0.1)
                    most = int((room + 0.5) // digit)
                    self.assertTrue(self.check(doc, 0, run, "8" * most)["fits"])
                    self.assertFalse(self.check(doc, 0, run, "8" * (most + 1))["fits"])
                    code, detail = status(self.replace, doc, 0, run, "8" * (most + 1))
                    self.assertEqual((code, detail[:3]), (409, "放不下"))
                    self.replace(doc, 0, run, "8" * most)       # and the most that fits stays clear
                    with fitz.open(self.save(doc)["path"]) as d:
                        line = [engine._frame(r)[0](*o)[0] for r in engine.list_runs(d, 0)
                                for s in r.spans for c, o, _ in s.chars if c == "8"]
                    self.assertAlmostEqual(max(line) - min(line), digit * (most - 1), delta=0.1)
                    self.assertGreaterEqual(min(line) + (700 if angle == 90 else 0), 240 - self.PAD - room - 0.6)
                    server.undo(server.DocReq(doc=doc))

    def test_align_close_neighbour(self):
        """A number that grew up to the left rule, next to a cell whose text ends at that
        rule: the two stay two texts, and editing the number again leaves the other alone."""
        doc = self.align_table([(0, 0, "right", "箱箱箱"), (0, 1, "right", "35"), (1, 1, "right", "1290")], extra="箱")
        most = "8" * int((self.run_of(doc, 0, "35")["available_width"] + 0.5) // fitz.Font("cjk").text_length("0", fontsize=synth.SIZE))
        self.assertGreaterEqual(len(most), 8)
        near = self.run_of(doc, 0, "箱箱箱")["bbox"]
        for text in (most, "7"):
            old = "35" if text == most else most
            self.replace(doc, 0, self.run_of(doc, 0, old), text)
            self.assertEqual(self.run_of(doc, 0, "箱箱箱")["bbox"], near)
            self.assertEnds(doc, text, 0, end=240 - self.PAD)
        self.save(doc)

    def test_align_trailing_space(self):
        """The edge is where the last visible character ends."""
        doc = self.align_table([(0, 1, "right", "35")])
        end = self.ends(self.run_of(doc, 0, "35"))[1]
        sp = fitz.Font("cjk").text_length(" ", fontsize=synth.SIZE)
        w = fitz.Font("cjk").text_length("35", fontsize=synth.SIZE)
        doc = self.align_table([(0, 1, end - w, "35 ")], name="trail")
        self.assertGreater(sp, 1)
        self.replace(doc, 0, self.run_of(doc, 0, "35 "), "108")
        self.assertEnds(doc, "108", 0, end=end)
        # Word also sets that space off from the number: what is typed must not land behind the gap.
        for angle in (0, 90, 270):
            for new in ("350 ", "350", "3 "):
                with self.subTest(angle=angle, new=new):
                    doc = self.align_table([(0, 1, end - w, "35"), (0, 1, end + 0.3 * synth.SIZE, " "),
                                            (1, 1, "right", "1290")], angle, name="set")
                    run = next(r for r in server.runs(doc, 0) if r["text"].startswith("35 "))
                    self.replace(doc, 0, run, new)
                    self.assertEnds(doc, new.strip(), angle, end=end)
                    self.assertTrue(self.save(doc)["search"]["ok"])

    def test_align_shrink(self):
        doc = self.align_table([(0, 1, "right", "35")])
        end = self.ends(self.run_of(doc, 0, "35"))[1]
        self.assertLess(self.replace(doc, 0, self.run_of(doc, 0, "35"), "8" * 15, shrink=True)["size_used"], synth.SIZE)
        a, b = self.ends(self.run_of(doc, 0, "8" * 15))
        self.assertGreater(a, 171.5)
        self.assertAlmostEqual(b, end, delta=0.1)

    def test_align_preview(self):
        """The pictures before and after show the number where it was and all it grew to."""
        doc = self.align_table([(0, 1, "right", "35")])
        run = self.run_of(doc, 0, "35")
        r = self.replace(doc, 0, run, "8" * 9)
        before, after = (fitz.Pixmap(base64.b64decode(r[k])) for k in ("before_png_b64", "after_png_b64"))
        self.assertEqual((before.width, before.height), (after.width, after.height))
        scale = server.PREVIEW_DPI / 72
        new = self.run_of(doc, 0, "8" * 9)["bbox"]
        self.assertAlmostEqual(before.width, (new[2] - new[0] + 2 * server.PREVIEW_PAD) * scale, delta=3)

        def dark(pix, a, b):                    # any ink between a and b (pt from the crop's left)?
            y = pix.height // 2
            return any(sum(pix.pixel(x, j)[:3]) < 300 for x in range(int(a * scale), int(b * scale))
                       for j in range(y - 8, y + 8))
        grown = (server.PREVIEW_PAD + 4, server.PREVIEW_PAD + run["bbox"][0] - new[0] - 2)
        self.assertEqual((dark(before, *grown), dark(after, *grown)), (False, True))

    def test_align_undo_find_draft(self):
        """Undo replays, find and replace, and a recovered draft put it at the same place."""
        doc = self.align_table([(0, 1, "right", "35"), (1, 1, "right", "35"),
                                (2, 0, "center", "35"), (3, 0, "center", "2468")])
        end = 240 - self.PAD
        q = {"doc": doc, "query": "35", "replacement": "10800"}
        hits = server.find(server.FindReq(**q))["hits"]
        self.assertEqual([h["status"] for h in hits], ["ok"] * 3)
        refs = [server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")}) for h in hits]
        server.find_preview(server.FindPreviewReq(**q, **refs[0].model_dump()))
        self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=refs))["applied"], 3)

        def look(d):
            return sorted((r["text"], *(round(v, 1) for v in r["bbox"])) for r in server.runs(d, 0))
        after = look(doc)
        self.assertEqual(sum(abs(b[3] - end) < 0.1 for b in after), 2)
        centred = [b for b in after if b[0] == "10800" and abs(b[2] - hits[2]["bbox"][1]) < 1]
        self.assertEqual(len(centred), 1)
        self.assertAlmostEqual((centred[0][1] + centred[0][3]) / 2, 135, delta=0.1)
        run = server.runs(doc, 0)[0]
        self.replace(doc, 0, run, "7")
        server.undo(server.DocReq(doc=doc))                     # replays the batch from the original
        self.assertEqual(look(doc), after)
        s = server.SESSIONS[doc]
        s.ops = drafts.decode(json.loads(json.dumps(drafts.encode(s.ops))), server.DRAFT_TYPES)
        s.rebuild()
        self.assertEqual(look(doc), after)

    def reopened(self, doc):
        """The saved file, opened as a new document."""
        out = self.save(doc)
        self.assertTrue(out["ok"])
        return server.open_doc(server.OpenReq(path=out["path"], fresh=True))["doc_id"]

    def test_align_left_not_moved(self):
        """Left-aligned numbers in a narrow column, where nothing but the blank could tell:
        made shorter they stay at their start."""
        cases = {"same width": ([(0, 0, 107.2, "35"), (1, 0, 107.2, "74")], (100, 126.52), 107.2),
                 "one row": ([(0, 0, 112.5, "35")], (100, 129), 112.5),
                 "indented": ([(0, 0, 127.4, "35")], (100, 143), 127.4)}
        for angle in (0, 90, 270):
            for name, (cells, cols, start) in cases.items():
                with self.subTest(angle=angle, case=name):
                    doc = self.align_table(cells, angle, cols=cols, name="keep" + name[:3])
                    for new in ("7", "35"):
                        self.replace(doc, 0, self.run_of(doc, 0, "35" if new == "7" else "7"), new)
                        self.assertEnds(doc, new, angle, start=start)
                    self.replace(doc, 0, self.run_of(doc, 0, "35"), "7")
                    doc = self.reopened(doc)
                    self.assertEnds(doc, "7", angle, start=start)

    def test_align_indent_not_moved(self):
        """However deep the indent, and though the right rule is near: a left-aligned number
        that no other line vouches for keeps its start when made shorter, or longer within
        its room. Two lines of one width, or one line."""
        w = fitz.Font("cjk").text_length("35", fontsize=synth.SIZE)
        for angle in (0, 90, 270):
            for before in (27.4, 28, 29.2, 40, 60):
                for rows in (1, 2):
                    with self.subTest(angle=angle, before=before, rows=rows):
                        x = 100 + before
                        doc = self.align_table([(0, 0, x, "35"), (1, 0, x, "74")][:rows], angle,
                                               cols=(100, x + w + 5.4), name="indent")
                        self.replace(doc, 0, self.run_of(doc, 0, "35"), "7")
                        self.assertEnds(doc, "7", angle, start=x)
                        again = self.reopened(doc)
                        self.assertEnds(again, "7", angle, start=x)
                        for old, new in (("7", "35"), ("35", "8")):
                            self.replace(doc, 0, self.run_of(doc, 0, old), new)
                            self.assertEnds(doc, new, angle, start=x)

    def test_align_either(self):
        """Nothing tells the alignment: from the left end while the text fits there, else the
        right end stays. The same by hand, after another edit, by find and replace, after an
        undo and from a draft; and the room shown agrees with what is let through."""
        w = lambda t: fitz.Font("cjk").text_length(t, fontsize=synth.SIZE)
        for angle in (0, 90, 270):
            cells = [(0, 1, 240 - 5.4 - w("35"), "35"), (1, 1, 240 - 5.4 - w("74"), "74")]
            doc = self.align_table(cells, angle, ".", name="either")
            start, end = self.ends(self.run_of(doc, 0, "35"), angle)
            room = self.run_of(doc, 0, "35")["available_width"]
            self.assertAlmostEqual(room, 70 - 5.4 - 2, delta=0.1)
            self.assertLess(w("35."), 240 - 2 - start + 0.5)            # fits from the left end
            most = "8" * int((room + 0.5) // w("8"))
            texts = ("7", "35.", "108", "12345", most, "9", "74.", "35")
            old = "35"
            for new in texts:                       # each a re-edit of the last
                with self.subTest(angle=angle, new=new):
                    want = {"start": start} if w(new) <= 240 - 2 - start + 0.5 else {"end": end}
                    seen = self.check(doc, 0, self.run_of(doc, 0, old), new)
                    self.assertTrue(seen["fits"])
                    self.assertAlmostEqual(seen["available_width"], room, delta=0.1)
                    self.replace(doc, 0, self.run_of(doc, 0, old), new)
                    self.assertEnds(doc, new, angle, **want)
                    got = self.run_of(doc, 0, new)
                    self.assertAlmostEqual(got["available_width"], room, delta=0.1)
                    over = self.check(doc, 0, got, most + "8")
                    self.assertFalse(over["fits"])
                    self.assertGreater(over["new_width"], over["available_width"] + 0.5)
                    self.assertEqual(status(self.replace, doc, 0, got, most + "8")[0], 409)
                    # the same text typed first, and by find and replace
                    for by_find in (False, True)[:1 if new == "35" else 2]:   # find and replace refuses 35 by 35
                        d2 = self.align_table(cells, angle, ".", name="either2")
                        if by_find:
                            q = {"doc": d2, "query": "35", "replacement": new}
                            h = server.find(server.FindReq(**q))["hits"][0]
                            self.assertEqual(h["status"], "ok")
                            server.find_replace(server.FindApplyReq(
                                **q, hits=[server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")})]))
                        else:
                            self.replace(d2, 0, self.run_of(d2, 0, "35"), new)
                        self.assertEnds(d2, new, angle, **want)
                    old = new
            look = lambda: sorted((r["text"], *(round(v, 1) for v in r["bbox"])) for r in server.runs(doc, 0))
            self.replace(doc, 0, self.run_of(doc, 0, "35"), "108")
            after = look()
            self.replace(doc, 0, self.run_of(doc, 0, "108"), "7")
            server.undo(server.DocReq(doc=doc))
            self.assertEqual(look(), after)
            s = server.SESSIONS[doc]
            s.ops = drafts.decode(json.loads(json.dumps(drafts.encode(s.ops))), server.DRAFT_TYPES)
            s.rebuild()
            self.assertEqual(look(), after)
            self.replace(doc, 0, self.run_of(doc, 0, "108"), "7")       # still knows where it began
            self.assertEnds(doc, "7", angle, start=start)
            self.replace(doc, 0, self.run_of(doc, 0, "7"), most + "88", shrink=True)
            self.assertEnds(doc, most + "88", angle, end=end)
            self.assertGreater(self.ends(self.run_of(doc, 0, most + "88"), angle)[0], 171.5)

    def test_align_either_spaces(self):
        """Spaces before or after the number do not make it drift: the digit stays where the
        first one was, whatever spaces are typed around it."""
        def digit(r):                           # where the first one starts
            return min(b[0] for sp in r.spans for c, _, b in sp.chars if not c.isspace())
        for text in (" 35", "35 "):
            for new in (" 7", "7", "7 "):
                with self.subTest(text=text, new=new):
                    doc = self.align_table([(0, 1, 220, text)], cols=(100, 170, 238, 300), name="sp")
                    base = server.SESSIONS[doc].base
                    self.assertEqual(engine.cell_room(base, engine.list_runs(base, 0)[0]).align, "either")
                    first = lambda: digit(engine.list_runs(server.SESSIONS[doc].base, 0)[0])
                    start = first()
                    self.replace(doc, 0, server.runs(doc, 0)[0], new)
                    self.assertAlmostEqual(first(), start, delta=0.1)
                    self.replace(doc, 0, server.runs(doc, 0)[0], new.replace("7", "8"))
                    self.assertAlmostEqual(first(), start, delta=0.1)

    # A cell of a real Word table: "1", a gap, and a space that hangs over the right rule.
    HANG_SIZE, HANG_GAP, HANG_RULE = 18.38, 5.17, 4.4      # pt; the last: from the digit to the rule

    def hang_table(self, texts, angle, u=None, cols=(340, 422.3, 500), gap=HANG_GAP, name="hang"):
        """One row per text, each with its space set off by the gap. u: where the texts start;
        by default they end HANG_RULE before the rule. Returns the open doc and (start, end)
        of the first text."""
        w = lambda t: fitz.Font("cjk").text_length(t, fontsize=self.HANG_SIZE)
        rows, rules = [], []
        for i, t in enumerate(texts):
            v, a = 200 + 40 * i, cols[1] - self.HANG_RULE - w(t) if u is None else u
            for x in cols:
                rules.append({0: (x, v - 24, x, v + 16), 90: (v - 24, 700 - x, v + 16, 700 - x),
                              270: (v - 16, x, v + 24, x)}[angle])
            for x, s in ((a, t), (a + w(t) + gap, " ")):
                rows.append({0: (x, v), 90: (v, 700 - x), 270: (v, x)}[angle] + (s, angle))
            if not i:
                at = a, a + w(t)
        p = synth.lines(self.dir / f"{name}-{angle}.pdf", rows, "0123456789. ", rules=rules, size=self.HANG_SIZE)
        return server.open_doc(server.OpenReq(path=str(p), fresh=True))["doc_id"], at

    def assertInCell(self, doc, text, angle, start=None, end=None, cell=(340, 422.3)):
        """text reads as typed, in one run, and each of its characters is inside the cell."""
        runs = [r for r in engine.list_runs(server.SESSIONS[doc].base, 0) if r.text.strip() == text]
        self.assertEqual(len(runs), 1, [r.text for r in engine.list_runs(server.SESSIONS[doc].base, 0)])
        at = [self.ends({"bbox": b}, angle) for sp in runs[0].spans for c, _, b in sp.chars if not c.isspace()]
        a, b = min(x[0] for x in at), max(x[1] for x in at)
        self.assertGreaterEqual(a, cell[0])
        self.assertLessEqual(b, cell[1])
        for got, want in ((a, start), (b, end)):
            if want is not None:
                self.assertAlmostEqual(got, want, delta=0.1, msg=f"{text} {angle}")

    def test_align_hanging_space(self):
        """A number whose space hangs over the right rule, in a column of one width: a digit
        more does not land behind that space, in the next cell. By
        hand, by find and replace, edited again, undone, from a draft, saved and reopened."""
        w = lambda t: fitz.Font("cjk").text_length(t, fontsize=self.HANG_SIZE)
        for angle in (0, 90, 270):
            for new in ("10", "10 ", "7", "7 ", "123"):
                for by_find in (False, True):
                    with self.subTest(angle=angle, new=new, by_find=by_find):
                        doc, (start, end) = self.hang_table(("1", "2", "4"), angle)
                        run = self.run_of(doc, 0, "1 ")
                        self.assertGreater(self.ends(run, angle)[1], 422.3)         # the space is outside
                        want = {"start": start} if new.strip() == "7" else {"end": end}
                        if by_find:
                            q = {"doc": doc, "query": "1", "replacement": new}
                            h = server.find(server.FindReq(**q))["hits"][0]
                            self.assertEqual(h["status"], "ok")
                            ref = server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")})
                            self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=[ref]))["applied"], 1)
                        else:
                            self.assertTrue(self.check(doc, 0, run, new)["fits"])
                            self.replace(doc, 0, run, new)
                        text = new.strip()
                        self.assertInCell(doc, text, angle, **want)
                        self.assertAlmostEqual(run["available_width"], end - 342, delta=0.1)
                        got = next(r for r in server.runs(doc, 0) if r["text"].strip() == text)
                        self.replace(doc, 0, got, "56")                             # again, and back
                        self.assertInCell(doc, "56", angle, end=end)
                        got = self.run_of(doc, 0, "56")
                        self.replace(doc, 0, got, "8")
                        self.assertInCell(doc, "8", angle, start=start)
                        server.undo(server.DocReq(doc=doc))
                        self.assertInCell(doc, "56", angle, end=end)
                        server.undo(server.DocReq(doc=doc))
                        self.assertInCell(doc, text, angle, **want)
                        s = server.SESSIONS[doc]
                        s.ops = drafts.decode(json.loads(json.dumps(drafts.encode(s.ops))), server.DRAFT_TYPES)
                        s.rebuild()
                        self.assertInCell(doc, text, angle, **want)
                        self.assertInCell(self.reopened(doc), text, angle, **want)
            with self.subTest(angle=angle, new="as many as fit"):
                doc, _ = self.hang_table(("1", "2", "4"), angle)
                most = int((end - 342 + 0.5) // w("8"))
                run = self.run_of(doc, 0, "1 ")
                self.assertTrue(self.check(doc, 0, run, "8" * most)["fits"])
                self.assertFalse(self.check(doc, 0, run, "8" * (most + 1))["fits"])
                self.replace(doc, 0, run, "8" * (most + 2), shrink=True)
                self.assertInCell(doc, "8" * (most + 2), angle, end=end)

    def test_align_hanging_space_left(self):
        """The same space after left-aligned text, told by the column or by the small blank
        on its left: the text keeps its start and may fill its own cell, not the next."""
        w = lambda t: fitz.Font("cjk").text_length(t, fontsize=self.HANG_SIZE)
        for angle in (0, 90, 270):
            for texts, u, room in ((("35", "1"), 400, 24), (("35",), 346, 28), (("35",), 346, 24)):
                with self.subTest(angle=angle, texts=texts, room=room):
                    rule = u + room + 2
                    doc, _ = self.hang_table(texts, angle, u=u, cols=(340, rule, 500), gap=rule - u - w("35") + 1)
                    cell = (340, rule)
                    run = self.run_of(doc, 0, "35 ")
                    self.assertAlmostEqual(run["available_width"], room, delta=0.1)
                    old = "35 "
                    for new in ("7", "350", "35.", "3"):
                        run = self.run_of(doc, 0, old)
                        fits = w(new) <= room + 0.5
                        self.assertEqual(self.check(doc, 0, run, new)["fits"], fits)
                        if not fits:
                            self.assertEqual(status(self.replace, doc, 0, run, new)[0], 409)
                            continue
                        self.replace(doc, 0, run, new)
                        self.assertInCell(doc, new, angle, start=u, cell=cell)
                        server.SESSIONS[doc].rebuild()
                        self.assertInCell(doc, new, angle, start=u, cell=cell)
                        self.assertInCell(self.reopened(doc), new, angle, start=u, cell=cell)
                        old = new
                    self.replace(doc, 0, self.run_of(doc, 0, old), "123456", shrink=True)
                    self.assertInCell(doc, "123456", angle, start=u, cell=cell)

    def test_align_same_width_right(self):
        """A right-aligned column of numbers all of one width: a digit more has room, and once
        saved the longer number and the others show the alignment to the next edit."""
        for angle in (0, 90, 270):
            with self.subTest(angle=angle):
                doc = self.align_table([(r, 1, "right", t) for r, t in enumerate(("35", "74", "12"))], angle, name="same")
                old = "35"
                for new in ("108", "12345"):
                    self.assertTrue(self.check(doc, 0, self.run_of(doc, 0, old), new)["fits"])
                    self.replace(doc, 0, self.run_of(doc, 0, old), new)
                    self.assertEnds(doc, new, angle, end=240 - self.PAD)
                    old = new
                doc = self.reopened(doc)
                self.assertEnds(doc, "12345", angle, end=240 - self.PAD)
                self.replace(doc, 0, self.run_of(doc, 0, "12345"), "7")
                self.assertEnds(doc, "7", angle, end=240 - self.PAD)

    def test_align_center_after_others(self):
        """The rows that show a centred column are the original's: replaced in one batch, or
        edited one after another, until all are of one width, each still keeps its middle."""
        cells = [(0, 1, "center", "1"), (1, 1, "center", "12"), (2, 1, "center", "13")]
        for angle in (0, 90, 270):
            for batch in (True, False):
                with self.subTest(angle=angle, batch=batch):
                    doc = self.align_table(cells, angle, name=f"batch{batch}")
                    if batch:
                        q = {"doc": doc, "query": "1", "replacement": "44"}
                        hits = server.find(server.FindReq(**q))["hits"]
                        self.assertEqual([h["status"] for h in hits], ["ok"] * 3)
                        refs = [server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")}) for h in hits]
                        self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=refs))["applied"], 3)
                        new = ("44", "442", "443")
                    else:
                        new = ("45", "7", "8")
                        for a, b in zip(("1", "12", "13"), new):
                            self.replace(doc, 0, self.run_of(doc, 0, a), b)
                    for text in new:
                        self.assertEnds(doc, text, angle, middle=205)
                    server.SESSIONS[doc].rebuild()
                    for text in new:
                        self.assertEnds(doc, text, angle, middle=205)

    def test_align_currency_stays(self):
        """An amount with a $ in the same cell: whatever the amount becomes, by hand or by
        find and replace, also after saving and opening again, the $ stays where it is. "$ " too: MuPDF counts from the end of the space."""
        tables = {"narrow": ([(0, 0, "right", "25.00")], (100, 154), False),
                  "column": ([(0, 0, "right", "25.00"), (1, 0, "right", "1234.00")], (100, 180), True)}

        def change(doc, old, new, by_find):
            run = self.run_of(doc, 0, old)
            if not self.check(doc, 0, run, new)["fits"]:
                self.assertEqual(status(self.replace, doc, 0, run, new)[0], 409)
                return False
            if by_find:
                q = {"doc": doc, "query": old, "replacement": new}
                h = server.find(server.FindReq(**q))["hits"][0]
                self.assertEqual(h["status"], "ok")
                ref = server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")})
                self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=[ref]))["applied"], 1)
            else:
                self.replace(doc, 0, run, new)
            return True

        for angle in (0, 90, 270):
            for name, (cells, cols, grows) in tables.items():
                for sign in ("$", "$ "):
                    for by_find in (False, True):
                        with self.subTest(angle=angle, table=name, sign=sign, by_find=by_find):
                            doc = self.align_table([(0, 0, 104, sign)] + cells, angle, "$ .", cols, "cash")

                            def dollar(d):
                                r = next(r for r in server.runs(d, 0) if r["text"].startswith("$"))
                                self.assertEqual(r["text"].strip(), "$")
                                self.assertAlmostEqual(self.ends(r, angle)[0], 104, delta=0.1)
                            old, grew = "25.00", False
                            for n in range(1, 12):              # a digit more until it is refused
                                new = "1" * n + "25.00"
                                if not change(doc, old, new, by_find):
                                    break
                                old, grew = new, True
                                dollar(doc)
                            else:
                                self.fail("never refused")
                            self.assertEqual(grew, grows)
                            doc = self.reopened(doc)
                            dollar(doc)
                            end = self.ends(self.run_of(doc, 0, old), angle)[1]
                            self.assertTrue(change(doc, old, "7.00", by_find))
                            dollar(doc)
                            if grows:
                                self.assertEnds(doc, "7.00", angle, end=end)
                            dollar(self.reopened(doc))

    def test_align_old_draft(self):
        """An edit from a draft of an older version was laid out from the left: it still is."""
        doc = self.align_table([(0, 1, "right", "35")])
        run = self.run_of(doc, 0, "35")
        s = server.SESSIONS[doc]
        s.ops = [server.Edit(0, tuple(engine.list_runs(s.base, 0)[0].bbox), "7", False, orig_available_width=20.0)]
        s.rebuild()
        self.assertEnds(doc, "7", 0, start=self.ends(run)[0])

    # Drafts the 0.7.0 code wrote (tests/make_old_drafts.py), continued by this version.
    OLD = json.loads((HERE / "old_drafts.json").read_text(encoding="utf-8"))
    OLD_CELLS = {"hang": (340, 422.3, 500)}                  # rules; the other cases:
    OLD_COLS = (60, 170, 280, 390)
    OLD_PAIRS = {"seam": (60, 186), "facing": (60, 186), "ruled": (60, 140, 210)}   # rules the text stays between
    OLD_ALONE = [n for n in dict.fromkeys(c["name"] for c in OLD["cases"])
                 if n.split()[0] not in ("seam", "facing", "ruled", "many")]

    def resume(self, draft: dict, pdf: Path) -> str:
        drafts.write_draft(server.data_dir, "old1", {**draft, "path": str(pdf), "draft_id": "old1",
                                                    "out_path": str(pdf.with_name(pdf.stem + "_edited.pdf"))})
        return server.draft_resume(server.DraftReq(id="old1"))["doc_id"]

    def old_drafts(self, names=None):
        """Each old draft: (the case, its PDF, a function that opens the draft anew)."""
        self.enterContext(mock.patch.object(server, "data_dir", self.dir / "data"))
        for i, case in enumerate(self.OLD["cases"]):
            if names and case["name"] not in names:
                continue
            pdf = self.dir / f"old{i}.pdf"
            pdf.write_bytes(zlib.decompress(base64.b64decode(self.OLD["pdfs"][case["pdf"]])))

            def again(case=case, pdf=pdf):
                self.tearDown()
                return self.resume(case["draft"], pdf)
            with self.subTest(case=case["name"], angle=case["angle"]):
                yield case, pdf, again

    def remade(self, case, pdf) -> str:
        """The same edits made by this version, from the original file."""
        self.tearDown()
        doc = server.open_doc(server.OpenReq(path=str(pdf), fresh=True))["doc_id"]
        for old, new, *shrink in case["edits"]:
            self.replace(doc, 0, self.cell(doc, old), new, shrink=bool(shrink))
        return doc

    def cell(self, doc, text) -> dict:
        """The run that reads text, spaces aside: 0.7.0 leaves one in the middle of "1 0"."""
        found = [r for r in server.runs(doc, 0) if "".join(r["text"].split()) == text.strip()]
        self.assertEqual(len(found), 1, f"{text!r}: {[r['text'] for r in server.runs(doc, 0)]}")
        return found[0]

    def glyphs(self, doc, text) -> list[tuple]:
        """The characters of the one run that reads text, and where each is."""
        runs = [r for r in engine.list_runs(server.SESSIONS[doc].base, 0) if "".join(r.text.split()) == text.strip()]
        self.assertEqual(len(runs), 1, f"{text!r} does not stand by itself on the page")
        return [(c, sp.font, round(sp.size, 2), *(round(v, 2) for v in o))
                for sp in runs[0].spans for c, o, _ in sp.chars if not c.isspace()]

    def assertGlyphs(self, got, want):
        self.assertEqual([g[:3] for g in got], [w[:3] for w in want])
        for g, w in zip(got, want):
            self.assertAlmostEqual(g[3], w[3], delta=0.03)
            self.assertAlmostEqual(g[4], w[4], delta=0.03)

    def assertAsked(self, got, want):
        """The same answers; widths to 0.03 pt: a width read back from a page is rounded."""
        self.assertEqual({k: v for k, v in got.items() if not isinstance(v, float)},
                         {k: v for k, v in want.items() if not isinstance(v, float)})
        for k, v in want.items():
            if isinstance(v, float):
                self.assertAlmostEqual(got[k], v, delta=0.03, msg=k)

    def old_cell(self, case, text) -> tuple[float, float]:
        """The rules around the cell whose last edit in the draft typed text."""
        op = next(o["#fields"] for o in reversed(case["draft"]["ops"])
                  if o["#type"] == "Edit" and o["#fields"]["text"].strip() == text.strip())
        a = self.ends({"bbox": op["result_bbox"]["#tuple"]}, case["angle"])[0]
        cols = self.OLD_CELLS.get(case["name"].split()[0], self.OLD_COLS)
        return max(x for x in cols if x <= a), min(x for x in cols if x > a)

    def assertInside(self, path, page, angle, text, cell):
        """In the saved file text is in one run, every character of it between the cell's rules."""
        with fitz.open(str(path)) as d:
            runs = [r for r in engine.list_runs(d, page) if r.text.strip() == text.strip()]
        self.assertEqual(len(runs), 1)
        for c, _, b in (c for sp in runs[0].spans for c in sp.chars):
            if not c.isspace():
                a, z = self.ends({"bbox": b}, angle)
                self.assertTrue(cell[0] <= a and z <= cell[1], (text, c, a, z, cell))

    def test_align_old_draft_replays(self):
        """An old draft opens with every edit where 0.7.0 put it, also after it is written again."""
        for case, pdf, again in self.old_drafts():
            doc = again()
            ops = [o["#fields"] for o in case["draft"]["ops"] if o["#type"] == "Edit"]

            def same():
                edits = server.SESSIONS[doc].edits
                self.assertEqual(len(edits), len(ops))
                for e, o in zip(edits, ops):
                    self.assertTrue(e.old)
                    self.assertEqual([round(v, 3) for v in e.result_bbox],
                                     [round(v, 3) for v in o["result_bbox"]["#tuple"]])
            same()
            server.SESSIONS[doc].rebuild()
            same()
            self.tearDown()                         # left again without a change, and resumed
            doc = server.draft_resume(server.DraftReq(id="old1"))["doc_id"]
            same()

    def test_align_old_draft_continued(self):
        """An old draft's cell edited again is measured and set as if this version had made
        the whole draft: by hand, shrunk, by find and replace, after undo; and saved."""
        for case, pdf, again in self.old_drafts(self.OLD_ALONE):
            cells = [e[1].strip() for e in case["edits"]][-3 if case["name"] == "neighbours" else -1:]

            def asked(doc, old, new):
                """All the window shows before the edit is made."""
                run = self.cell(doc, old)
                c = self.check(doc, 0, run, new)
                h = next(h for h in server.find(server.FindReq(doc=doc, query=run["text"].strip(), replacement=new))["hits"]
                         if h["bbox"] == run["bbox"])
                return {"room": run["available_width"],
                        **{k: c[k] for k in ("fits", "ok", "new_width", "box_width", "available_width")},
                        **{"find " + k: h[k] for k in ("status", "available_width", "new_width")}}, h
            todo = [(old, new) for old in cells for new in ("70", "9 ", "12345678")]
            want = {}
            doc = self.remade(case, pdf)
            for old, new in todo:
                ask = asked(doc, old, new)[0]
                self.replace(doc, 0, self.cell(doc, old), new, shrink=not ask["fits"])
                want[old, new] = ask, self.glyphs(doc, new)
                server.undo(server.DocReq(doc=doc))
            doc = again()
            for old, new in todo:
                with self.subTest(old=old, new=new):
                    ask, at = want[old, new]
                    run, was = self.cell(doc, old), self.glyphs(doc, old)
                    got, h = asked(doc, old, new)
                    self.assertAsked(got, ask)
                    if ask["fits"]:
                        q = {"doc": doc, "query": run["text"].strip(), "replacement": new}
                        ref = server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")})
                        server.find_preview(server.FindPreviewReq(**q, **ref.model_dump()))
                        r = server.find_replace(server.FindApplyReq(**q, hits=[ref]))
                        self.assertEqual(r["applied"], 1, r)
                        self.assertGlyphs(self.glyphs(doc, new), at)
                        server.undo(server.DocReq(doc=doc))
                        self.assertGlyphs(self.glyphs(doc, old), was)
                    else:
                        self.assertEqual(status(self.replace, doc, 0, run, new)[0], 409)
                    self.replace(doc, 0, self.cell(doc, old), new, shrink=not ask["fits"])
                    self.assertGlyphs(self.glyphs(doc, new), at)
                    server.SESSIONS[doc].rebuild()
                    self.assertGlyphs(self.glyphs(doc, new), at)
                    out = self.save(doc)
                    self.assertInside(out["path"], 1 if case["name"] == "hang pages" else 0, case["angle"], new,
                                      self.old_cell(case, old))
                    server.undo(server.DocReq(doc=doc))
                    self.assertGlyphs(self.glyphs(doc, old), was)

    def assertClear(self, doc, case, texts):
        """Saved, and in the file the first line reads texts: no character of one over a
        character of the other, none over a rule."""
        kind, angle = case["name"].split()[0], case["angle"]
        cells, found = self.OLD_PAIRS[kind], []
        with fitz.open(self.save(doc)["path"]) as d:
            for c, o, b in engine.page_chars(d[0]):
                if not c.isspace() and 190 < o[1 if angle == 0 else 0] < 210:
                    found.append((*self.ends({"bbox": b}, angle), c))
        found.sort()
        self.assertEqual("".join(c for *_, c in found), "".join(texts))
        for (a, b, _), (a2, _, _) in zip(found, found[1:]):
            self.assertLessEqual(b, a2 + 0.05, found)
        for i, text in enumerate(texts):
            at = found[:len(texts[0])] if i == 0 else found[len(texts[0]):]
            lo, hi = (cells[i], cells[i + 1]) if len(cells) > 2 else cells
            self.assertTrue(lo <= at[0][0] and at[-1][1] <= hi, (text, at, lo, hi))

    def grown(self, doc, old) -> str:
        """Edits the cell to the longest number that is let in. Whatever is asked, the page,
        the check, find, its preview, replace and writing give one answer."""
        for n in range(8, 0, -1):
            new, run = "6" * n if old != "6" * n else "7" * n, self.cell(doc, old)
            c, q = self.check(doc, 0, run, new), {"doc": doc, "query": old, "replacement": new}
            h = next(h for h in server.find(server.FindReq(**q))["hits"] if h["bbox"] == run["bbox"])
            self.assertEqual([c["available_width"], h["available_width"]], [run["available_width"]] * 2)
            self.assertEqual((h["status"], h["new_width"]), ("ok" if c["fits"] else "too_wide", c["new_width"]))
            ref = server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")})
            if not c["fits"]:
                self.assertEqual(status(self.replace, doc, 0, run, new)[0], 409)
                self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=[ref]))["applied"], 0)
                continue
            server.find_preview(server.FindPreviewReq(**q, **ref.model_dump()))
            self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=[ref]))["applied"], 1)
            by_find = self.glyphs(doc, new)
            server.undo(server.DocReq(doc=doc))
            self.replace(doc, 0, self.cell(doc, old), new)
            self.assertEqual(self.glyphs(doc, new), by_find)
            return new
        self.fail(f"nothing fits where {old} is")

    def test_align_old_draft_beside(self):
        """Both numbers on a line were made shorter by 0.7.0. Whichever is edited next, and
        however long, back or undone the other one is by then: they keep clear of each other
        and of the rules."""
        names = [n for n in dict.fromkeys(c["name"] for c in self.OLD["cases"]) if n.split()[0] in self.OLD_PAIRS]
        for case, pdf, again in self.old_drafts(names):
            kind = case["name"].split()[0]
            room = lambda text: self.cell(doc, text)["available_width"]
            put = lambda old, new: self.replace(doc, 0, self.cell(doc, old), new)
            undo = lambda: server.undo(server.DocReq(doc=doc))

            doc = again()                               # the left one back as it was, then the right one longer
            self.assertClear(doc, case, ("1", "4"))
            first = room("4")
            put("1", "123")
            self.assertClear(doc, case, ("123", "4"))
            self.assertAlmostEqual(room("4"), first, delta=0.05)
            right = self.grown(doc, "4")
            self.assertGreaterEqual(len(right), 2)      # as long as it was in the original, at least
            self.assertClear(doc, case, ("123", right))

            doc = again()                               # the right one longer, then the left one
            right = self.grown(doc, "4")
            self.assertGreaterEqual(len(right), 2)
            self.assertClear(doc, case, ("1", right))
            put("1", "123")
            self.assertClear(doc, case, ("123", right))
            left = self.grown(doc, "123")
            self.assertGreaterEqual(len(left), 3)
            self.assertClear(doc, case, (left, right))

            doc = again()                               # the left one as long as it can be
            left = self.grown(doc, "1")
            self.assertGreaterEqual(len(left), 3)
            self.assertClear(doc, case, (left, "4"))
            narrow = room("4")
            if kind == "facing":
                self.assertLess(narrow, first - 5)
            else:                                       # it grew the other way
                self.assertAlmostEqual(narrow, first, delta=0.05)
            undo()                                      # and undone: measured again, not remembered
            self.assertAlmostEqual(room("4"), first, delta=0.05)
            put("1", left)
            self.assertAlmostEqual(room("4"), narrow, delta=0.05)
            put(left, "8")                              # or made shorter
            self.assertAlmostEqual(room("4"), first, delta=0.05)
            right = self.grown(doc, "4")
            self.assertClear(doc, case, ("8", right))
            server.SESSIONS[doc].rebuild()
            self.assertClear(doc, case, ("8", right))

            if kind == "ruled":                         # nothing of the other cell matters
                doc = self.remade(case, pdf)
                self.assertAlmostEqual(room("4"), first, delta=0.05)
                self.assertEqual(len(self.grown(doc, "4")), len(right))

    def test_align_old_draft_opens_original_once(self):
        """However many cells an old draft edited, listing and finding opens the original as
        often as for one cell."""
        count = {}
        for case, pdf, again in self.old_drafts(("right", "many")):
            if case["angle"]:
                continue
            doc = again()
            with mock.patch.object(server.Session, "original", autospec=True, side_effect=server.Session.original) as m:
                edited = sum(r["edited"] for r in server.runs(doc, 0))
                self.assertEqual(edited, len(case["edits"]))
                hits = server.find(server.FindReq(doc=doc, query=case["edits"][0][1][0], replacement="6"))["hits"]
                self.assertTrue(hits)
                server.runs(doc, 0)
                count[case["name"]] = m.call_count
        self.assertEqual(count, {"right": 1, "many": 1})

    def test_align_old_draft_saved_again(self):
        """Continued, closed and resumed: nothing moves, neither the old edits nor the new
        ones, and the next edit and undo go on from there. Pages added or moved do not matter."""
        for case, pdf, again in self.old_drafts(("hang", "hang chain", "hang pages", "right", "center")):
            old, angle = case["edits"][-1][1].strip(), case["angle"]
            doc = self.remade(case, pdf)
            self.replace(doc, 0, self.cell(doc, old), "70")
            seventy = self.glyphs(doc, "70")
            self.replace(doc, 0, self.cell(doc, "70"), "6")
            six = self.glyphs(doc, "6")
            doc = again()
            was = self.glyphs(doc, old)
            server.pages_insert(server.InsertReq(doc=doc, at=0, path=str(self.src["table"]), ranges="1-2"))
            order = list(range(len(server.layout(doc)["pages"])))
            server.pages_move(server.MoveReq(doc=doc, order=order[::-1]))
            server.pages_delete(server.PagesReq(doc=doc, positions=[len(order) - 1]))
            self.replace(doc, 0, self.cell(doc, old), "70")
            self.assertGlyphs(self.glyphs(doc, "70"), seventy)
            self.tearDown()
            doc = server.draft_resume(server.DraftReq(id="old1"))["doc_id"]
            self.assertGlyphs(self.glyphs(doc, "70"), seventy)
            self.replace(doc, 0, self.cell(doc, "70"), "6")
            self.assertGlyphs(self.glyphs(doc, "6"), six)
            self.save(doc)
            for text, want in (("70", seventy), (old, was)):
                server.undo(server.DocReq(doc=doc))
                self.assertGlyphs(self.glyphs(doc, text), want)
            self.replace(doc, 0, self.cell(doc, old), "70")
            self.assertGlyphs(self.glyphs(doc, "70"), seventy)

    def test_align_new_draft_not_measured_again(self):
        """A draft of this version is continued with what it stored, left-aligned cells too."""
        for case, pdf, _ in self.old_drafts(("hang chain", "right", "center", "left")):
            old = case["edits"][-1][1].strip()
            doc = self.remade(case, pdf)
            was = self.glyphs(doc, old)
            data = drafts.read_draft(server.data_dir, server.SESSIONS[doc].draft_id)
            self.replace(doc, 0, self.cell(doc, old), "70")
            want = self.glyphs(doc, "70")
            self.tearDown()
            with mock.patch.object(server.Session, "again", side_effect=AssertionError("measured again")):
                doc = self.resume(data, pdf)
                self.assertEqual(self.glyphs(doc, old), was)
                self.replace(doc, 0, self.cell(doc, old), "70")
                self.assertEqual(self.glyphs(doc, "70"), want)

    def test_align_old_draft_cell_not_found(self):
        """The original cell cannot be found: it says so (no room), it does not guess."""
        for case, pdf, again in self.old_drafts(("hang", "right")):
            doc = again()
            old = case["edits"][-1][1].strip()
            run, was = self.cell(doc, old), self.glyphs(doc, old)
            with mock.patch.object(server.Session, "peers", return_value=[]):
                self.assertEqual(self.cell(doc, old)["available_width"], 0)
                for new in ("70", old, "1"):
                    self.assertFalse(self.check(doc, 0, run, new)["fits"])
                    for shrink in (False, True):
                        self.assertEqual(status(lambda: self.replace(doc, 0, run, new, shrink=shrink))[0], 409)
                h = server.find(server.FindReq(doc=doc, query=old, replacement="70"))["hits"]
                self.assertEqual([x["status"] for x in h if x["bbox"] == run["bbox"]], ["too_wide"])
            self.assertEqual(self.glyphs(doc, old), was)

    # ------------------- numbers on one line, ordinary edits ----

    BESIDE = (60, 120, 180, 240)

    def beside(self, aligns, angle, ruled) -> str:
        """Numbers on one line, one per column. ruled: with a rule between the columns, else
        only at both ends. Two more lines show how each column is aligned."""
        cols = self.BESIDE[:len(aligns) + 1]
        cells = [(r, c, a, f"{t}{c}") for r, t in enumerate(("12", "3", "456")) for c, a in enumerate(aligns)]
        if ruled:
            return self.align_table(cells, angle, cols=cols, name="beside")
        ends = (cols[0], cols[-1])
        w = lambda t: fitz.Font("cjk").text_length(t, fontsize=synth.SIZE)
        at = lambda c, a, t: {"left": cols[c] + self.PAD, "right": cols[c + 1] - self.PAD - w(t),
                              "center": (cols[c] + cols[c + 1] - w(t)) / 2}[a]
        return self.align_table([(r, 0, at(c, a, t), t) for r, c, a, t in cells], angle, cols=ends, name="beside")

    def first_line(self, path, angle) -> list[tuple]:
        """(start, end, character) of the first line, from the file."""
        with fitz.open(str(path)) as d:
            return sorted((*self.ends({"bbox": b}, angle), c) for c, o, b in engine.page_chars(d[0])
                          if not c.isspace() and 190 < o[1 if angle == 0 else 0] < 210)

    def assertApart(self, doc, angle, lo, hi, chars=None) -> list[tuple]:
        """Saved as ok, and in the file nothing on the line is over anything else or over the rules."""
        found = self.first_line(self.save(doc)["path"], angle)
        for (_, b, _), (a2, _, _) in zip(found, found[1:]):
            self.assertLessEqual(b, a2 + 0.05, found)
        self.assertTrue(lo <= found[0][0] and found[-1][1] <= hi, (found, lo, hi))
        if chars is not None:
            self.assertEqual("".join(c for *_, c in found), chars)
        return found

    def longest(self, doc, old, digit) -> str:
        """Edits the cell to the longest number that is let in. The page, the check, find,
        its preview and replace give one answer. The new text may end up close to the next
        one and be read together with it, so nothing is looked up afterwards."""
        run = self.cell(doc, old)
        most = int((run["available_width"] + engine.FIT_TOL) / fitz.Font("cjk").text_length(digit, fontsize=synth.SIZE)) + 1
        for n in range(most, 0, -1):
            new = digit * n
            c, q = self.check(doc, 0, run, new), {"doc": doc, "query": old, "replacement": new}
            self.assertEqual(c["available_width"], run["available_width"])
            h = next(h for h in server.find(server.FindReq(**q))["hits"] if h["bbox"] == run["bbox"])
            self.assertEqual((h["available_width"], h["status"]),
                             (c["available_width"], "ok" if c["fits"] else "too_wide"))
            ref = server.HitRef(**{k: h[k] for k in ("page", "bbox", "start", "end")})
            if c["fits"]:
                self.assertLess(n, most)
                server.find_preview(server.FindPreviewReq(**q, **ref.model_dump()))
                self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=[ref]))["applied"], 1)
                by_find = server.SESSIONS[doc].edits[-1].glyphs
                server.undo(server.DocReq(doc=doc))
                self.replace(doc, 0, self.cell(doc, old), new)
                place = lambda gs: [(g.ch, round(g.x, 2), round(g.y, 2), g.size) for g in gs]
                self.assertEqual(place(server.SESSIONS[doc].edits[-1].glyphs), place(by_find))
                return new
            self.assertEqual(status(self.replace, doc, 0, run, new)[0], 409)
            self.assertEqual(server.find_replace(server.FindApplyReq(**q, hits=[ref]))["applied"], 0)
        self.fail(f"nothing fits where {old} is")

    def test_align_beside(self):
        """No old draft: one number made shorter, the ones beside it as long as they can be,
        then the first one as long as it can be. They were written over each other, and
        saving said ok."""
        self.enterContext(mock.patch.object(server, "data_dir", self.dir / "data"))
        for aligns in (("right", "right"), ("left", "center", "right")):
            n = len(aligns)
            for angle, ruled, order in itertools.product((0, 90, 270), (False, True),
                                                         [(*range(k, n), *range(k)) for k in range(n)]):
                with self.subTest(aligns=aligns, angle=angle, ruled=ruled, order=order):
                    self.tearDown()
                    doc = self.beside(aligns, angle, ruled)
                    lo, hi = self.BESIDE[0], self.BESIDE[n]
                    i, *rest = order
                    text = [f"12{c}" for c in range(n)]
                    self.replace(doc, 0, self.cell(doc, text[i]), "8")
                    text[i], first = "8", self.cell(doc, "8")["available_width"]
                    for j in rest:
                        text[j] = self.longest(doc, text[j], str(j + 3))
                        self.assertApart(doc, angle, lo, hi, "".join(text))
                    before = self.first_line(server.SESSIONS[doc].out_path, angle)
                    text[i] = self.longest(doc, "8", "9")
                    sess = server.SESSIONS[doc]                 # not saved yet: there is a draft
                    data, pdf = drafts.read_draft(server.data_dir, sess.draft_id), Path(sess.path)
                    after = self.assertApart(doc, angle, lo, hi, "".join(text))
                    # Undone and made again, rebuilt, and resumed from the draft: all in the same place.
                    server.undo(server.DocReq(doc=doc))
                    self.assertApart(doc, angle, lo, hi)
                    self.assertEqual(self.first_line(server.SESSIONS[doc].out_path, angle), before)
                    self.replace(doc, 0, self.cell(doc, "8"), text[i])
                    server.SESSIONS[doc].rebuild()
                    self.assertEqual(self.assertApart(doc, angle, lo, hi, "".join(text)), after)
                    self.tearDown()
                    doc = self.resume(data, pdf)
                    self.assertEqual(self.assertApart(doc, angle, lo, hi, "".join(text)), after)
                    # The others undone: the room is what it was.
                    for _ in range(n):
                        server.undo(server.DocReq(doc=doc))
                    self.assertAlmostEqual(self.cell(doc, "8")["available_width"], first, delta=0.05)

    def test_align_beside_close(self):
        """The number beside it was edited, but is not reached: nothing is refused that would
        not be written over it, however close it comes."""
        digit = fitz.Font("cjk").text_length("0", fontsize=synth.SIZE)
        for angle in (0, 90, 270):
            for i, aligns in ((0, ("left", "right")), (1, ("left", "right"))):
                with self.subTest(angle=angle, i=i):
                    self.tearDown()
                    doc = self.beside(aligns, angle, False)
                    self.replace(doc, 0, self.cell(doc, f"12{i}"), "8")
                    other = self.longest(doc, f"12{1 - i}", "4")
                    mine = self.longest(doc, "8", "9")
                    line = self.assertApart(doc, angle, self.BESIDE[0], self.BESIDE[2])
                    k = len(mine) if i == 0 else len(other)
                    self.assertLess(line[k][0] - line[k - 1][1], digit)      # one more would not have fitted

    def test_align_beside_shorter_again(self):
        """The number beside it grew and shrank again: this one gets its whole room back."""
        for angle in (0, 90, 270):
            with self.subTest(angle=angle):
                self.tearDown()
                doc = self.beside(("left", "right"), angle, False)
                self.replace(doc, 0, self.cell(doc, "120"), "8")
                room = self.cell(doc, "8")["available_width"]
                long = self.longest(doc, "121", "4")
                self.assertLess(self.cell(doc, "8")["available_width"], room - 5)
                self.replace(doc, 0, self.cell(doc, "8"), "9")       # edited while there was less
                self.replace(doc, 0, self.cell(doc, long), "5")
                self.assertAlmostEqual(self.cell(doc, "9")["available_width"], room, delta=0.05)

    def test_align_beside_added_text(self):
        """Text added on the line counts as well, and only for what would be written over it."""
        doc = self.beside(("left", "right"), 0, False)
        self.replace(doc, 0, self.cell(doc, "120"), "8")
        room = self.cell(doc, "8")["available_width"]
        a = server.add(server.AddReq(doc=doc, page=0, x=110, y=197, text="7"))
        self.assertLess(self.cell(doc, "8")["available_width"], room - 5)
        new = self.longest(doc, "8", "9")
        self.assertGreater(len(new), 3)
        self.assertApart(doc, 0, self.BESIDE[0], self.BESIDE[2], new + "7" + "121")
        self.assertTrue(a)

    def test_align_beside_grown_before(self):
        """The number beside it was already long when this one was first edited, and is short
        now: the room is what it would be had that never been long."""
        self.enterContext(mock.patch.object(server, "data_dir", self.dir / "data"))
        for angle, ruled, i in itertools.product((0, 90, 270), (False, True), (0, 1)):
            with self.subTest(angle=angle, ruled=ruled, i=i):
                self.tearDown()
                mine, other, lo, hi = f"12{i}", f"12{1 - i}", self.BESIDE[0], self.BESIDE[2]
                doc = self.beside(("left", "right"), angle, ruled)
                self.replace(doc, 0, self.cell(doc, mine), "8")
                room = self.cell(doc, "8")["available_width"]       # it was never long
                self.tearDown()
                doc = self.beside(("left", "right"), angle, ruled)
                long = self.longest(doc, other, "4")
                self.replace(doc, 0, self.cell(doc, mine), "8")
                less = self.cell(doc, "8")["available_width"]
                if not ruled:
                    self.assertLess(less, room - 5)
                self.replace(doc, 0, self.cell(doc, long), "5")
                self.assertAlmostEqual(self.cell(doc, "8")["available_width"], room, delta=0.05)
                server.undo(server.DocReq(doc=doc))                 # long again
                self.assertAlmostEqual(self.cell(doc, "8")["available_width"], less, delta=0.05)
                self.replace(doc, 0, self.cell(doc, long), "5")
                sess = server.SESSIONS[doc]
                data, pdf = drafts.read_draft(server.data_dir, sess.draft_id), Path(sess.path)
                self.tearDown()
                doc = self.resume(data, pdf)
                self.assertAlmostEqual(self.cell(doc, "8")["available_width"], room, delta=0.05)
                new = self.longest(doc, "8", "9")
                line = self.assertApart(doc, angle, lo, hi, new + "5" if i == 0 else "5" + new)
                server.SESSIONS[doc].rebuild()                      # replayed: nothing moves
                self.assertEqual(self.assertApart(doc, angle, lo, hi), line)
                # And the other one may not be written over what this one takes now.
                self.longest(doc, "5", "6")
                self.assertApart(doc, angle, lo, hi)

    def test_align_beside_added_before(self):
        """The same with text that was added beside it, and taken away since; also when this
        one had to be written smaller meanwhile."""
        self.enterContext(mock.patch.object(server, "data_dir", self.dir / "data"))
        for align, x in (("left", 82), ("right", 88)):
            for shrink in (False, True):
                with self.subTest(align=align, shrink=shrink):
                    self.tearDown()
                    doc = self.beside((align,), 0, True)
                    self.replace(doc, 0, self.cell(doc, "120"), "8")
                    room = self.cell(doc, "8")["available_width"]
                    server.undo(server.DocReq(doc=doc))
                    server.add(server.AddReq(doc=doc, page=0, x=x + (12 if align == "left" else -12), y=197, text="6"))
                    self.replace(doc, 0, self.cell(doc, "120"), "88888" if shrink else "8", shrink=shrink)
                    old = "88888" if shrink else "8"
                    self.assertLess(self.cell(doc, old)["available_width"], room - 5)
                    ops = server.SESSIONS[doc].ops
                    server.remove(server.RemoveReq(doc=doc, op=next(k for k, o in enumerate(ops)
                                                                    if isinstance(o, server.AddOp))))
                    self.assertAlmostEqual(self.cell(doc, old)["available_width"], room, delta=0.05)
                    if not shrink:
                        self.assertApart(doc, 0, *self.BESIDE[:2], self.longest(doc, "8", "9"))

    # ------------------------------------------- tight lines ----

    def chars(self, path, page: int = 0) -> list[tuple]:
        """(character, x, y) of everything on the page but spaces."""
        with fitz.open(str(path)) as d:
            return sorted((c, round(o[0], 1), round(o[1], 1)) for c, o, _ in engine.page_chars(d[page])
                          if not c.isspace())

    def assertChars(self, got: list[tuple], want: list[tuple]) -> None:
        """The same characters, each within 0.15pt."""
        left = list(got)
        for c, x, y in want:
            hit = next((g for g in left if g[0] == c and abs(g[1] - x) <= 0.15 and abs(g[2] - y) <= 0.15), None)
            self.assertIsNotNone(hit, f"{c} at {x}, {y} is gone or moved: {got}")
            left.remove(hit)
        self.assertEqual(left, [])

    def edit_in_place(self, rows: list[tuple], i: int, new: str, extra: str = "", **kw) -> None:
        """Replace row i in a file of its own and save: the row reads new, the old text is
        gone, every other row is where it was, the original is untouched."""
        p = synth.lines(self.dir / "tight.pdf", rows, new + extra, **kw)
        before = p.read_bytes()
        alone = [self.chars(synth.lines(self.dir / f"alone{j}.pdf", [r], new + extra, **kw))
                 for j, r in enumerate(rows)]
        doc = server.open_doc(server.OpenReq(path=str(p), fresh=True))["doc_id"]
        run = self.run_of(doc, 0, rows[i][2])
        self.assertTrue(self.check(doc, 0, run, new)["ok"])
        self.replace(doc, 0, run, new)
        self.run_of(doc, 0, new)
        saved = self.save(doc)
        self.assertEqual(saved["kept"]["checked"], sum(len(a) for j, a in enumerate(alone) if j != i))
        x, y, _, a = rows[i]
        want = self.chars(synth.lines(self.dir / "want.pdf", [(x, y, new, a)], rows[i][2] + extra, **kw))
        self.assertChars(self.chars(saved["path"]), want + [c for j, a in enumerate(alone) if j != i for c in a])
        self.assertEqual(p.read_bytes(), before)
        server.close(server.DocReq(doc=doc))

    def test_tight_lines(self):
        """Lines 8 to 14pt apart in 11pt type (each box overlaps its neighbours'): the
        middle one is replaced, the ones above and below stay."""
        for angle in (0, 90, 270):
            for pitch in (8, 10, 12, 14):
                for old, new in (("鸡腿 x2", "牛肉 x30"), ("旧字甲", "新文")):
                    with self.subTest(angle=angle, pitch=pitch, old=old):
                        dx, dy = (0, pitch) if angle == 0 else (pitch, 0)
                        rows = [(200 + dx * k, 300 + dy * k, t, angle)
                                for k, t in enumerate(("上面 A1", old, "下面 B2"))]
                        self.edit_in_place(rows, 1, new)

    def test_tight_outer_lines(self):
        """The first and the last line, with a neighbour on one side only."""
        rows = [(72, 100 + 8 * k, t, 0) for k, t in enumerate(("鸡腿 x2", "旧字邻格", "蛋 30"))]
        self.edit_in_place(rows, 0, "鸡腿 x30")
        self.edit_in_place(rows, 2, "蛋")

    def test_tight_cells(self):
        """Cells right against their left and right neighbours, and lines above and below."""
        rows = [(100, 100, "左格", 0), (132, 100, "中间", 0), (164, 100, "右格", 0),
                (132, 91, "上面", 0), (132, 109, "下面", 0)]
        rules = [(131, 80, 131, 115), (163, 80, 163, 115)]
        self.edit_in_place(rows, 1, "牛", rules=rules)
        self.edit_in_place(rows, 1, "牛肉", rules=rules)

    def test_tight_rotated_page(self):
        rows = [(200, 300 + 8 * k, t, 0) for k, t in enumerate(("上面 A1", "鸡腿 x2", "下面 B2"))]
        for rot in (90, 180, 270):
            with self.subTest(rot=rot):
                self.edit_in_place(rows, 1, "牛肉 x3", rotate=rot)

    def tight(self, name: str = "tight.pdf") -> tuple[str, Path]:
        p = synth.lines(self.dir / name, [(72, 100 + 9 * k, t, 0) for k, t in enumerate(
            ("鸡腿 x2", "旧字邻格", "鸡蛋 30", "鸡翅 4"))], "牛肉鸭x50")
        return server.open_doc(server.OpenReq(path=str(p)))["doc_id"], p

    def test_tight_other_paths(self):
        """The same page through every way an edit is applied: the same cell twice, its
        neighbour, undo (replayed from the original), find and replace, then the page
        moved behind a blank one and turned."""
        doc, p = self.tight()
        before = p.read_bytes()
        self.replace(doc, 0, self.run_of(doc, 0, "鸡腿 x2"), "牛肉 x50")
        self.replace(doc, 0, self.run_of(doc, 0, "牛肉 x50"), "牛 5")
        self.replace(doc, 0, self.run_of(doc, 0, "旧字邻格"), "旧字")
        self.replace(doc, 0, self.run_of(doc, 0, "鸡翅 4"), "鸭")
        server.undo(server.DocReq(doc=doc))
        server.undo(server.DocReq(doc=doc))
        self.assertEqual([r["text"] for r in sorted(server.runs(doc, 0), key=lambda r: r["bbox"][1])],
                         ["牛 5", "旧字邻格", "鸡蛋 30", "鸡翅 4"])
        hits = server.find(server.FindReq(doc=doc, query="鸡", replacement="鸭"))["hits"]
        done = server.find_replace(server.FindApplyReq(doc=doc, query="鸡", replacement="鸭", hits=[
            {k: h[k] for k in ("page", "bbox", "start", "end")} for h in hits]))
        self.assertEqual((done["applied"], done["skipped"]), (2, []))
        server.pages_insert(server.InsertReq(doc=doc, at=0))
        server.pages_rotate(server.RotateReq(doc=doc, positions=[1], angle=90))
        saved = self.save(doc)
        self.assertEqual(saved["kept"]["checked"], len("旧字邻格"))
        with fitz.open(saved["path"]) as d:
            self.assertEqual([r.text for r in sorted(engine.list_runs(d, 1), key=lambda r: r.bbox[1])],
                             ["牛 5", "旧字邻格", "鸭蛋 30", "鸭翅 4"])
        self.assertEqual(p.read_bytes(), before)

    def test_tight_cleared(self):
        """A cell emptied down to one space: its neighbours stay and are not mistaken for it."""
        doc, _ = self.tight()
        self.replace(doc, 0, self.run_of(doc, 0, "旧字邻格"), " ")
        self.assertEqual([r["text"] for r in server.runs(doc, 0)], ["鸡腿 x2", "鸡蛋 30", "鸡翅 4"])
        self.assertIsNone(server.SESSIONS[doc].edits[0].result_bbox)

    def test_overlapping_text_refused(self):
        """Other text right on top of the run: refused in plain words, the copy and the
        edits made before are as they were, and nothing is written."""
        p = synth.lines(self.dir / "over.pdf", [(72, 100, "鸡腿", 0), (72.5, 100.3, "旧字", 0), (72, 200, "蛋", 0)], "牛肉")
        doc = server.open_doc(server.OpenReq(path=str(p)))["doc_id"]
        self.replace(doc, 0, self.run_of(doc, 0, "蛋"), "肉")
        was = [r["text"] for r in server.runs(doc, 0)]
        run = next(r for r in server.runs(doc, 0) if "鸡" in r["text"])
        self.assertEqual(status(self.replace, doc, 0, run, "牛肉"), (409, server.TOO_CLOSE))
        self.assertEqual([r["text"] for r in server.runs(doc, 0)], was)
        self.assertEqual(len(server.SESSIONS[doc].ops), 1)
        self.assertFalse(p.with_stem("over_edited").exists())
        self.save(doc)

    def test_save_reports_a_lost_neighbour(self):
        """The old way of erasing (the run's whole box) takes the neighbour's text along:
        the save must say so, not 已保存."""
        def whole_box(page, run):
            page.add_redact_annot(fitz.Rect(run.bbox))
            page.apply_redactions(images=0, graphics=0)
        doc, _ = self.tight()
        with mock.patch.object(engine, "_erase", whole_box):
            self.replace(doc, 0, self.run_of(doc, 0, "鸡腿 x2"), "牛肉 x50")
            saved = server.save(server.SaveReq(doc=doc))
        self.assertFalse(saved["ok"])
        self.assertTrue(saved["unsaved"])
        self.assertFalse(saved["kept"]["ok"])
        self.assertIn("第 1 页：有 4 个没改过的字", saved["kept"]["failures"][0])

    # ---------------------------------------- fonts of the text nobody edited ----

    def pieces(self, pieces, below=(), name: str = "pieces") -> tuple[str, Path]:
        """One line in several fonts and perhaps a second, only its own subsets to write with."""
        self.use_fonts(local=False)
        p = synth.two_latin(self.dir / f"{name}.pdf", pieces, below)
        return server.open_doc(server.OpenReq(path=str(p)))["doc_id"], p

    def test_font_no_longer_used(self):
        """The only text in a font deleted or written over: the font goes, the file is good."""
        for i, (what, old, new) in enumerate((("deleted", "DE", ""), ("written over", "DE", "AB"))):
            with self.subTest(what):
                doc, _ = self.pieces([("sans", "ABAB"), ("cjk", "鸡蛋"), ("mono", "DE")], [("sans", "AB")], f"p{i}")
                run = next(r for r in server.runs(doc, 0) if "DE" in r["text"])
                self.replace(doc, 0, run, run["text"].replace(old, new))
                s = self.save(doc)
                self.assertTrue(s["fonts_unchanged"])
                self.assertEqual((s["fonts_added"], s["fonts_removed"], s["fonts_failures"]), ([], [synth.MONO], []))
                self.assertEqual(s["kept"]["checked"], 2)

    def test_font_registered_but_unused(self):
        """A font the page lists and no text uses goes with the save: no failure."""
        _, p = self.pieces([("sans", "ABAB"), ("cjk", "鸡蛋")])
        with fitz.open(str(p)) as d:
            d[0].insert_font(fontname="X", fontbuffer=synth.cjk_bytes())
            d.save(str(self.dir / "listed.pdf"))
        doc = server.open_doc(server.OpenReq(path=str(self.dir / "listed.pdf")))["doc_id"]
        run = server.runs(doc, 0)[0]
        self.replace(doc, 0, run, run["text"].replace("ABAB", "ABA"))
        s = self.save(doc)
        self.assertEqual((s["fonts_added"], len(s["fonts_removed"])), ([], 1))

    def test_font_of_unedited_text_changed(self):
        """Two unedited characters trade fonts in the written file. The list of fonts is
        the same and so is every position: it must still be reported."""
        real = engine.save_as_new

        def traded(*a, **kw):
            saved = real(*a, **kw)
            with fitz.open(saved.path) as d:
                f = {n: x for x, _, _, _, n, *_ in d[0].get_fonts()}
                kind, res = d.xref_get_key(d[0].xref, "Resources")
                at, pre = (int(res.split()[0]), "") if kind == "xref" else (d[0].xref, "Resources/")
                for name, xref in (("sans", f["mono"]), ("mono", f["sans"])):
                    d.xref_set_key(at, f"{pre}Font/{name}", f"{xref} 0 R")
                d.save(saved.path + ".tmp")
            os.replace(saved.path + ".tmp", saved.path)
            return saved
        doc, p = self.pieces([("cjk", "鸡蛋")], [("sans", "A"), ("cjk", "鸡"), ("mono", "A")])
        run = self.run_of(doc, 0, "鸡蛋")
        self.replace(doc, 0, run, run["text"].replace("蛋", "鸡"))
        with mock.patch.object(engine, "save_as_new", traded):
            s = server.save(server.SaveReq(doc=doc))
        self.assertEqual((s["fonts_added"], s["fonts_removed"]), ([], []))
        self.assertTrue(s["kept"]["ok"], s["kept"])                 # all there, where they were
        self.assertEqual((s["ok"], s["unsaved"], s["fonts_unchanged"]), (False, True, False))
        self.assertEqual(s["fonts_failures"], ["第 1 页：有 2 个没改过的字换了字体"])
        self.assertEqual(sorted(engine.font_names(str(p))), sorted(engine.font_names(s["path"])))

    SHARED = ("ArialMT-Identity-H", "ArialMT"), ("ArialMT", "ArialMT")

    def test_fonts_sharing_a_name(self):
        """Two fonts MuPDF gives one name, before the save or after it: another line edited
        is no change of font for theirs."""
        self.use_fonts(local=False)
        cut = "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
        for i, (what, one, two, kw) in enumerate((
                ("same inner name", *self.SHARED, {}),
                ("same inner name, one unused", *self.SHARED, {"use_two": False}),
                ("inner names of their own", ("ArialMT-Identity-H", "ArialMT"),
                 ("TimesNewRomanPSMT-Identity-H", "TimesNewRomanPSMT"), {"indirect": True}),
                ("cut to the same name, one unused", (cut + "One",) * 2, (cut + "Two",) * 2, {"use_two": False}))):
            with self.subTest(what):
                p = synth.shared_names(self.dir / f"s{i}.pdf", one, two, **kw)
                doc = server.open_doc(server.OpenReq(path=str(p)))["doc_id"]
                self.replace(doc, 0, self.run_of(doc, 0, "鸡肉牛丸"), "牛肉")
                s = server.save(server.SaveReq(doc=doc))
                self.assertEqual((s["fonts_failures"], s["ok"]), ([], True))
                self.assertEqual(s["kept"]["checked"], 9 if kw.get("use_two", True) else 6)

    def test_shared_name_hides_no_other_font(self):
        """Text that may be in either of two fonts, now in a third: reported."""
        ref, out = (str(synth.shared_names(self.dir / f"in{n}.pdf", *self.SHARED, first_in=n)) for n in (1, 3))
        for a, b in ((ref, out), (out, ref)):
            kept = engine.verify_kept(a, b, {})
            self.assertEqual((kept.failures, kept.font_failures), ([], ["第 1 页：有 6 个没改过的字换了字体"]))

    def test_unedited_page_is_compared_in_full(self):
        """A page nobody edited, the same letters on both sides: another font, or another
        place, must still be reported."""
        f = [synth.two_latin(self.dir / f"{n}.pdf", line) for n, line in (
            ("ref", [("cjk", "鸡"), ("sans", "A")]), ("font", [("cjk", "鸡"), ("mono", "A")]),
            ("place", [("cjk", "鸡"), ("sans", "A")]))]
        with fitz.open(str(f[2])) as d:
            x = d[0].get_contents()[0]
            d.update_stream(x, b"1 0 0 1 0 5 cm " + d.xref_stream(x))
            d.saveIncr()
        same, font, place = (engine.verify_kept(str(f[0]), str(o), {}) for o in f)
        self.assertEqual((same.ok, same.checked, same.failures, same.font_failures), (True, 2, [], []))
        self.assertEqual((font.failures, font.font_failures), ([], ["第 1 页：有 1 个没改过的字换了字体"]))
        self.assertEqual(place.failures, ["第 1 页：有 2 个没改过的字不见了或挪了位置"])

    def test_cli_font_no_longer_used(self):
        _, p = self.pieces([("sans", "ABAB"), ("cjk", "鸡蛋"), ("mono", "DE")])
        r = subprocess.run([sys.executable, "-m", "pdf_rewrite.cli", "replace", str(p), "--page", "0",
                            "--run", "0", "--text", "ABAB鸡蛋", "--yes"], cwd=HERE.parent, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"no longer used, not in the file: {synth.MONO}", r.stdout)
        self.assertNotIn("VERIFY FAIL", r.stdout)

    # ------------------------------------------------------ pairing characters ----

    @staticmethod
    def take_one_by_one(chars, wanted, tol):
        """engine._take the plain way: every wanted character against all of them."""
        left, missing = [c for c in chars if not c[0].isspace()], []
        for w in wanted:
            if w[0].isspace():
                continue
            dist = lambda c: max(abs(c[1][0] - w[1][0]), abs(c[1][1] - w[1][1]))
            best = min((c for c in left if c[0] == w[0]), key=dist, default=None)
            if best is None or dist(best) > tol:
                missing.append(w)
            else:
                left.remove(best)
        return left, missing

    def test_pairing_same_as_one_by_one(self):
        """Crowded, repeated, just inside and outside the tolerance, on and across the
        borders of the squares, negative positions: the same pairs as without squares."""
        rnd, tol, found = random.Random(20261227), engine.CHAR_TOL, 0
        for n in range(1500):
            size = rnd.choice((0.3, 1.5, 4, 30))
            grid = rnd.choice((None, 0.05, 0.1, 1))       # a grid: many equal distances, and borders hit exactly
            x0 = rnd.choice((0, -3, 500))

            def char():
                at = [x0 + rnd.uniform(-size, size) for _ in "xy"]
                return rnd.choice("111 2鸡"), tuple(round(v / grid) * grid if grid else v for v in at)
            chars = [(*char(), i) for i in range(rnd.randrange(60))]
            wanted = [(c, (x + rnd.choice((0, tol, -tol, rnd.uniform(-0.15, 0.15))),
                           y + rnd.choice((0, 0, tol, rnd.uniform(-0.15, 0.15)))), None)
                      for c, (x, y), _ in rnd.sample(chars, len(chars) * 2 // 3)]
            wanted += [(*char(), None) for _ in range(rnd.randrange(8))]
            left, missing = engine._take(chars, wanted, tol)
            self.assertEqual((left, missing), self.take_one_by_one(chars, wanted, tol), f"sample {n}")
            found += len(chars) - len(left)
        self.assertGreater(found, 10000)

    def test_pairing_across_a_border(self):
        for at in (engine.TAKE_CELL, 7 * engine.TAKE_CELL, 0.0, -engine.TAKE_CELL):
            for a, b in ((at - 0.04, at + 0.04), (at + 0.04, at - 0.04)):
                for p, q in (((a, 5.5), (b, 5.5)), ((5.5, a), (5.5, b)), ((a, a), (b, b)), ((a, b), (b, a))):
                    self.assertEqual(engine._take([("1", p, None)], [("1", q, None)], engine.CHAR_TOL), ([], []), (p, q))

    def test_pairing_long_table(self):
        """20,000 times the same digit: one against all the others takes minutes."""
        chars = [("1", (40 + 5.0 * (i % 100), 40 + 12.0 * (i // 100)), None) for i in range(20000)]
        t = time.perf_counter()
        self.assertEqual(engine._take(chars, chars[::-1], engine.CHAR_TOL), ([], []))
        self.assertLess(time.perf_counter() - t, 5)

    # ----------------------------------------- the font of a space (finding 2) ----

    def spaced(self, pieces, old: str, new: str) -> tuple[list[tuple], list[tuple]]:
        """Edit one line: [(character, x)] in the original and in the saved file."""
        p = synth.two_latin(self.dir / "fonts.pdf", pieces)
        doc = server.open_doc(server.OpenReq(path=str(p), fresh=True))["doc_id"]
        run = server.runs(doc, 0)[0]
        self.assertIn(old, run["text"])
        self.replace(doc, 0, run, run["text"].replace(old, new))
        out = []
        for f in (p, self.save(doc)["path"]):
            with fitz.open(str(f)) as d:
                out.append(sorted(((c, o[0]) for c, o, _ in engine.page_chars(d[0]) if not c.isspace()), key=lambda c: c[1]))
        server.close(server.DocReq(doc=doc))
        return out[0], out[1]

    def test_space_font(self):
        """What follows an inserted space moves by the width of the right font's space:
        sans 0.278 em, mono 0.6 em."""
        self.use_fonts(local=False)
        sans, mono = 0.278 * synth.SIZE, 0.6 * synth.SIZE
        line = [("sans", "Name"), ("mono", "ABDE"), ("sans", "end")]
        han = [("cjk", "鸡蛋"), ("mono", "AB"), ("cjk", "牛"), ("sans", "end")]
        for what, pieces, old, new, at, by in (
                ("inside the second font", line, "ABDE", "AB DE", 6, mono),
                ("inside the first font", line, "Name", "Na me", 2, sans),
                ("two fonts: the one before (sans)", line, "eA", "e A", 4, sans),
                ("two fonts: the one before (mono)", line, "Ee", "E e", 8, mono),
                ("Chinese before Latin: the line's Latin font", han, "蛋A", "蛋 A", 2, mono),
                ("Latin before Chinese: the line's Latin font", han, "B牛", "B 牛", 4, mono),
                ("Chinese before the other Latin font", han, "牛e", "牛 e", 5, mono)):
            with self.subTest(what):
                a, b = self.spaced(pieces, old, new)
                self.assertEqual([c for c, _ in a], [c for c, _ in b])
                for i, ((c, x), (_, y)) in enumerate(zip(a, b)):
                    self.assertAlmostEqual(y - x, by if i >= at else 0, delta=0.05, msg=f"{c} ({i})")

    # -------------------------------------------------------- small extras ----

    def widths_from_pdf_only(self, rows: list[tuple], dw: str, w: str = "null") -> str:
        """A page whose font has zeroed widths, and /DW and /W as given. -> doc"""
        p = synth.lines(self.dir / "dw.pdf", rows)
        self.zero_widths(p)
        with fitz.open(str(p)) as d:
            cid = int(re.search(r"(\d+) 0 R", d.xref_get_key(d[0].get_fonts()[0][0], "DescendantFonts")[1])[1])
            d.xref_set_key(cid, "W", w)
            d.xref_set_key(cid, "DW", dw)
            d.save(str(p) + ".tmp")
        os.replace(str(p) + ".tmp", p)
        return server.open_doc(server.OpenReq(path=str(p)))["doc_id"]

    def test_default_width(self):
        """A width given only as /DW (or left to its default, 1000) is used."""
        self.use_fonts(local=False)
        for dw in ("1000", "null", "900"):
            with self.subTest(dw=dw):
                doc = self.widths_from_pdf_only([(72, 100, "鸡腿蛋", 0), (72, 130, "牛肉", 0)], dw)
                self.replace(doc, 0, self.run_of(doc, 0, "鸡腿蛋"), "牛肉鸡腿")
                saved = self.save(doc)
                xs = [x for c, x, y in sorted(self.chars(saved["path"]), key=lambda c: c[1]) if y < 110]
                em = 0.9 if dw == "900" else 1
                for i, x in enumerate(xs):
                    self.assertAlmostEqual(x, 72 + i * em * synth.SIZE, delta=0.1)
                server.close(server.DocReq(doc=doc))

    def test_no_width_refused(self):
        """A character with no width in the font and none in the PDF (/W leaves it out, /DW
        is 0): refused before anything is written. The others can still be used."""
        self.use_fonts(local=False)
        gid = {c: synth.fitz.Font("cjk").has_glyph(ord(c)) for c in "鸡腿"}
        doc = self.widths_from_pdf_only([(72, 100, "鸡腿", 0), (72, 130, "牛肉", 0)], "0",
                                        "[" + " ".join(f"{g} [1000]" for g in gid.values()) + "]")
        run = self.run_of(doc, 0, "鸡腿")
        self.assertTrue(self.check(doc, 0, run, "腿鸡")["ok"])
        self.assertFalse(self.check(doc, 0, run, "牛肉")["ok"])
        code, why = status(self.replace, doc, 0, run, "牛肉")
        self.assertEqual(code, 409)
        self.assertTrue(why.startswith(server.D3), why)
        self.assertEqual(server.SESSIONS[doc].ops, [])

    def test_unsaved(self):
        """unsaved: is the copy something else than the last good file?"""
        doc, p = self.open("table")
        self.assertFalse(server.open_doc(server.OpenReq(path=str(p)))["unsaved"])
        self.assertTrue(self.replace(doc, 0, self.run_of(doc, 0, "素食鸡"), "牛肉丸")["unsaved"])
        self.assertFalse(self.save(doc)["unsaved"])
        self.assertTrue(self.replace(doc, 0, self.run_of(doc, 0, "乌鸡蛋"), "鸡蛋")["unsaved"])
        self.assertFalse(server.undo(server.DocReq(doc=doc))["unsaved"])       # a preview dropped
        r = server.undo(server.DocReq(doc=doc))                                # the saved edit undone
        self.assertEqual((r["edits"], r["unsaved"]), (0, True))
        saved = self.save(doc)
        self.assertFalse(saved["unsaved"])
        self.assertEqual(self.chars(saved["path"]), self.chars(p))

    def test_unsaved_when_the_file_is_replaced(self):
        """The last saved file changed or deleted by someone else: the edits are in no file
        until the next good write, also if the same file comes back meanwhile."""
        asked = lambda: server.unsaved(doc)["unsaved"]
        for save_as in (False, True):
            for gone in (False, True):
                with self.subTest(save_as=save_as, gone=gone):
                    doc, p = self.open("table", f"t{save_as}{gone}")
                    self.replace(doc, 0, self.run_of(doc, 0, "素食鸡"), "牛肉丸")
                    out = Path(self.save(doc, **({"out_name": p.stem + "_edited-2.pdf"} if save_as else {}))["path"])
                    self.assertEqual(out.stem, p.stem + ("_edited-2" if save_as else "_edited"))
                    self.assertFalse(asked())
                    with mock.patch.object(engine, "save_as_new", side_effect=OSError("disk full")), \
                            self.assertRaises(OSError):
                        server.save(server.SaveReq(doc=doc))
                    self.assertFalse(asked())                   # only failed: the file is as it was
                    st, good = out.stat(), out.read_bytes()
                    if gone:
                        out.unlink()
                    else:
                        shutil.copyfile(p, out)
                        code, why = status(server.save, server.SaveReq(doc=doc))    # and the user cancels
                        self.assertEqual((code, bool(why["exists"])), (409, True))
                    self.assertTrue(asked())
                    out.write_bytes(good)
                    os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))
                    self.assertTrue(asked())                    # not taken back
                    self.replace(doc, 0, self.run_of(doc, 0, "乌鸡蛋"), "鸡蛋")
                    self.assertTrue(server.undo(server.DocReq(doc=doc))["unsaved"])     # a preview dropped
                    self.assertFalse(self.save(doc)["unsaved"])
                    self.assertFalse(asked())

    def test_file_replaced_before_the_answer(self):
        """Checked, then changed by someone else before the save (or split) answers: the
        answer says unsaved."""
        for what, mod, name in (("save", server, "_check_overlays"), ("split", server, "_check_parts")):
            with self.subTest(what):
                doc, p = self.open("table", what)
                self.replace(doc, 0, self.run_of(doc, 0, "素食鸡"), "牛肉丸")
                real = getattr(mod, name)

                def then_replaced(*a):
                    done = real(*a)
                    shutil.copyfile(p, p.with_stem(f"{p.stem}_edited"))
                    return done
                with mock.patch.object(mod, name, then_replaced):
                    r = (server.save(server.SaveReq(doc=doc)) if what == "save" else
                         server.split(server.SplitReq(doc=doc, ranges="each")))
                self.assertEqual((r["ok"], r["unsaved"]), (True, True))

    def test_logs_without_error_text(self):
        """An exception's message can quote the PDF: the log has its type and place only."""
        secret = "客户机密-SECRET"
        doc, p = self.open("table")
        cell = self.run_of(doc, 0, "素食鸡")
        hit = server.find(server.FindReq(doc=doc, query="素食鸡", replacement="鸭"))["hits"][0]
        boom = RuntimeError(secret)
        with self.assertLogs(level="INFO") as logs:
            with mock.patch.object(engine, "replace_run", side_effect=boom):
                self.assertEqual(status(self.replace, doc, 0, cell, "牛肉丸")[0], 500)
                r = server.find_replace(server.FindApplyReq(doc=doc, query="素食鸡", replacement="鸭", hits=[
                    {k: hit[k] for k in ("page", "bbox", "start", "end")}]))
                self.assertNotIn(secret, str(r))
            with mock.patch.object(server.Session, "refresh_live", side_effect=[boom, None]):
                req = server.AddReq(doc=doc, page=0, x=72, y=700, text="鸡", style_bbox=cell["bbox"])
                self.assertEqual(status(server.add, req)[0], 500)
            with mock.patch.object(server, "Session", side_effect=boom):
                self.assertEqual(status(server.open_doc, server.OpenReq(path=str(p), fresh=True))[0], 422)
            try:
                raise boom
            except RuntimeError:
                rec = server.logging.getLogger("uvicorn.error")
                rec.error("Exception in ASGI application\n", exc_info=True)
        text = "\n".join(logs.output) + "".join(str(r.exc_text or "") for r in logs.records)
        self.assertNotIn(secret, text)
        self.assertGreaterEqual(text.count("RuntimeError at "), 5, text)

    def test_save_guard(self):
        self.assertSteps(save_guard_accept.run(self.copy("table")), SAVE_GUARD_STEPS)

    def test_origin(self):
        self.assertSteps(origin_accept.run(), ORIGIN_STEPS)

    def assertSteps(self, steps, count):
        failed = [f"FAIL  {name}  — {detail}"[:300] for name, ok, detail in steps if not ok]
        if failed:
            self.fail(f"{len(failed)}/{len(steps)} steps failed:\n" + "\n".join(failed))
        self.assertEqual(len(steps), count, "a step was skipped or added: update the count")


if __name__ == "__main__":
    unittest.main()
