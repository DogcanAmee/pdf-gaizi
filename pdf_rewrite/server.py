"""Local web service: the browser front end calls the engine through here.

    python -m pdf_rewrite.server [--no-browser]

Binds 127.0.0.1:7788 only. State lives in this process: per open PDF, the
original path, a working copy in memory and the list of edits. The working
copy is always "original + edits replayed in order"; /undo and /save rebuild
from the original, so the file on disk is never touched and the working copy
is never run through subset_fonts.

A run is identified by (page, bbox) as returned by /runs, not by its index:
a replacement rewrites the content stream and list_runs renumbers the page.

The service also supports new text, signatures and form
field values ("overlays"). They live in the same history (undo pops the latest
of any kind), but are always applied after every replacement: `base` is the
original plus replacements, the live copy is base plus overlays. Runs come from
base, so text added next to a cell never merges into the cell's run.

Page operations (delete, insert, reorder, rotate, merge) share the same history
but never touch content: every other operation keeps the page number it had in
the original, and the page operations only decide which pages the saved file
has and in what order (pages.py). /save rearranges an edited copy into that
layout as its last step, and compares against the original rearranged the same
way.
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import logging
import math
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote_plus

import pymupdf as fitz
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__, drafts, engine, findreplace, overlay, pages
from .compare import compare
from .fonts import LocalFontIndex

HOST, PORT = "127.0.0.1", 7788
current_port = PORT        # the port actually served; the menu-bar app may move off 7788
log = logging.getLogger("pdf_rewrite")


def _decoded(text: str) -> str:
    """text percent-decoded ("+" as space) until it stops changing: %256F -> %6F -> o.
    Each round that changes anything makes it shorter, so this ends; 32 rounds at most."""
    for _ in range(32):
        once = unquote_plus(text)
        if once == text:
            break
        text = once
    return unicodedata.normalize("NFKC", text)        # fullwidth letters -> ASCII


# secrets.token_urlsafe(OPEN_TOKEN_BYTES): 32 characters of A-Z a-z 0-9 - _.
OPEN_TOKEN_BYTES = 24


def _hide_open_token(text: str) -> str:
    """text (a logged request target: /…, http://…/…, *?…) with one-time tokens hidden.
    Rule 2, the main one: the path, and each query parameter (split on "&" and ";"), is replaced
    as a whole ("/…", "…") when it holds 8 characters in a row of a token issued in the last
    OPEN_TOKEN_TTL seconds and not used yet, as written or percent-decoded (repeatedly,
    fullwidth folded). That covers any spelling of the parameter name, and the token anywhere.
    Rule 1: a parameter whose name is exactly "open" as written is replaced by "open=…" whatever
    its value; this covers the line of the request that used the token, written after the token
    was forgotten. Decoding only decides: what is written is the raw text as it came, so %0A or
    %1B in a request cannot add log lines or control characters."""
    if "/" not in text and "?" not in text:       # client address, method, HTTP version, status
        return text
    path, q, query = text.partition("?")
    if _has_token_piece(path) or _has_token_piece(_decoded(path)):
        path = "/…"
    if not q:
        return path
    parts = re.split(r"([&;])", query)          # parameters at even positions, separators between
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 0 and part:
            if part.split("=", 1)[0] == "open":
                part = "open=…"
            elif _has_token_piece(part) or _has_token_piece(_decoded(part)):
                part = "…"
        out.append(part)
    return path + "?" + "".join(out)


class _HideOpenToken(logging.Filter):
    """uvicorn's access log writes the request URL; blank the one-time token in /?open=<token>."""
    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(_hide_open_token(a) if isinstance(a, str) else a for a in record.args)
        return True


def _where(ex: BaseException) -> str:
    """What the log may say about an error: its type and where in the code it was
    raised. Never its message (or a traceback, which ends with it): it can quote the
    PDF's text, and the log gets sent around."""
    out, seen = [], set()
    while ex is not None and id(ex) not in seen:
        seen.add(id(ex))
        at = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(ex.__traceback__)]
        out.append(f"{type(ex).__name__} at {' > '.join(at[-6:]) or '?'}")
        ex = ex.__cause__ or ex.__context__
    return " <- ".join(out)


class _NoErrorText(logging.Filter):
    """uvicorn logs an uncaught error of a request with its traceback: keep type and place only."""
    def filter(self, record):
        if record.exc_info:
            ex = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
            record.msg, record.args = "%s: %s", (str(record.msg).strip(), _where(ex) if ex else "?")
            record.exc_info = record.exc_text = None
        return True


logging.getLogger("uvicorn.error").addFilter(_NoErrorText())

# A filter on the logger survives uvicorn's logging dictConfig (only handlers are replaced).
logging.getLogger("uvicorn.access").addFilter(_HideOpenToken())

# Fonts a Word-made Chinese PDF needs; without Office most of them are missing.
FONT_CHECKLIST = [("微软雅黑", "MicrosoftYaHei"), ("微软雅黑 Bold", "MicrosoftYaHei-Bold"),
                  ("宋体", "SimSun"), ("MS Mincho", "MS Mincho"), ("MS Gothic", "MS-Gothic"),
                  ("Cambria", "Cambria"), ("Calibri", "Calibri")]
WEB = Path(__file__).parent / "web"
BBOX_TOL = 0.5          # pt; replay is deterministic, so bboxes match closely
PREVIEW_PAD = 20        # pt around the run in the before/after crops
PREVIEW_DPI = 200

LOCK = threading.Lock()  # PyMuPDF documents are not thread-safe
_font_index: LocalFontIndex | None = None

# Set by the app at startup.  None keeps tests and the command line from
# writing into the user's data folder.
data_dir: Path | None = None
file_picker = None                 # callable(types, prompt) -> path | None


def font_index() -> LocalFontIndex:
    global _font_index
    if _font_index is None:
        _font_index = LocalFontIndex()
    return _font_index


# --------------------------------------------------------------- state ----

@dataclass
class Edit:
    page: int
    bbox: tuple[float, ...]            # the run's bbox when the edit was made
    text: str
    shrink: bool
    result_bbox: tuple[float, ...] | None = None   # the new run's bbox after applying
    orig_available_width: float | None = None   # space available before any edit, used for re-edits
    orig_text: str | None = None       # the cell's text before any edit
    # How it sat in the cell (engine.Room: align, anchor). None: made by 0.7.0 or older,
    # which measured from the left end only. It stays None when the draft is written again.
    orig_align: str | None = None
    orig_anchor: tuple[float, ...] | None = None
    batch: str | None = None           # find & replace: undone together with its batch
    # Characters it took off the page, and wrote: set by every replay, for /save's
    # check.  Not part of the edit itself, so never in a draft (drafts.REPLAY).
    removed: list = field(default_factory=list, metadata=drafts.REPLAY)
    glyphs: list = field(default_factory=list, metadata=drafts.REPLAY)

    @property
    def old(self) -> bool:
        """Made by a version without alignment: replayed as it was, but its room is not
        passed on to later edits (Session.again)."""
        return self.orig_available_width is not None and self.orig_align is None

    @property
    def room(self) -> engine.Room | None:
        """The original cell's room; None before the edit is applied for the first time."""
        if self.orig_available_width is None:
            return None
        return engine.Room(self.orig_available_width, self.orig_align or "left", self.orig_anchor)

    @room.setter
    def room(self, room: engine.Room) -> None:
        self.orig_available_width, self.orig_align, self.orig_anchor = room.width, room.align, room.anchor


@dataclass
class AddOp:
    """New text at a placement (position + the run whose look it copies)."""
    page: int
    text: str
    place: overlay.Placement
    result_bbox: tuple[float, ...] | None = None
    # What it is written in: set by every replay, in no fixed order, so never in a draft.
    fonts: tuple[str, ...] = field(default=(), metadata=drafts.REPLAY)


@dataclass
class SigOp:
    page: int
    rect: tuple[float, float, float, float]
    sig: str                           # key into SIGNATURES


@dataclass
class FieldOp:
    page: int
    name: str
    rect: tuple[float, ...]
    value: str | bool
    approximate: bool = False          # Chinese drawn by MuPDF's built-in font, not the form's


SIGNATURES: dict[str, tuple[bytes, int, int]] = {}    # id -> (png, w, h), for this run of the app


def _reach(room: engine.Room) -> tuple[float, float]:
    """How wide its text may get, and how wide from the left end."""
    return room.width, room.anchor[0] if room.anchor else room.width


def _wider(a: engine.Room, b: engine.Room) -> bool:
    """By more than the rounding of positions read back."""
    return any(x > y + 0.05 for x, y in zip(_reach(a), _reach(b)))


@dataclass
class Cell:
    """What a run's next text is laid out over, and what it may take up."""
    run: engine.Run
    info: engine.PageFontInfo
    room: engine.Room
    # Along the writing direction: how far text may reach before it meets text on the line that
    # was edited or added (Session._limit); right_near is for text set from its left end.
    left: float = -math.inf
    right: float = math.inf
    right_near: float = math.inf

    def narrow(self) -> None:
        """Take from the room what the text nearby has taken since it was measured."""
        r, tol = self.room, engine.FIT_TOL
        old = engine._old_chars(engine._visible(self.run))
        a, b = old[0].u, old[-1].u + old[-1].adv
        start = a if r.align == "start" else engine._old_chars(self.run)[0].u
        anchor = r.anchor
        if r.align == "either":
            _, a, b = anchor
            start = a
        from_left = self.right_near - start if a >= self.left - tol else 0.0
        from_right = b - self.left if b <= self.right + tol else 0.0
        if r.align == "right":
            width = from_right
        elif r.align == "center":
            width = 2 * min((a + b) / 2 - self.left, self.right - (a + b) / 2)
        elif r.align == "either":
            near = min(anchor[0], from_left) if from_left > 0 else -1.0     # -1: not from the left end
            if near < anchor[0] - 0.05:
                anchor = (near, a, b)
            width = max(from_right, near)
        else:
            width = from_left
        width = max(width, 0.0)
        if width < r.width - 0.05 or anchor is not r.anchor:     # less is the rounding of positions read back
            self.room = engine.Room(min(width, r.width), r.align, anchor)

    def holds(self, d: engine.Decision) -> bool:
        """The laid-out text keeps clear of the text nearby. engine.decide lets any text
        through that is no wider than the last one: there may be less room now."""
        if self.room.width <= 0:
            return False
        at = [e for e, g in zip(_extents(self.run, d), d.glyphs) if not g.ch.isspace()]
        right = self.right_near if d.align == "left" else self.right
        return not at or (at[0][0] >= self.left - engine.FIT_TOL and at[-1][1] <= right + engine.FIT_TOL)


class Conflict(Exception):
    pass


class TooClose(Conflict):
    """Found only while erasing: the copy is already changed and must be rebuilt."""


CANNOT_OPEN = "打不开这个文件：它可能不是 PDF、已经损坏，或者加了密码"
# What the page shows when an edit is refused: plain words, no step names.
D3 = "缺字体：这台电脑上没有写这些字要用的字体"
TOO_CLOSE = "改不了：这段文字和旁边的字叠在一起，擦掉它会连旁边的字一起擦掉。旁边的字没有动"
D4 = "放不下：新文字比这里的位置宽，删几个字再试"


def _d3(d) -> str:
    """The font refusal, with the reason when it is more than a missing font (a
    font name MuPDF cut short that several fonts share)."""
    return "；".join(d.errors) or D3


def _same(a, b) -> bool:
    return all(abs(x - y) <= BBOX_TOL for x, y in zip(a, b))


def _extents(run: engine.Run, d: engine.Decision) -> list[tuple[float, float]]:
    """Where each of d.glyphs starts and ends along the writing direction. d.ends is from
    before the text was moved to its right end or middle, or shrunk."""
    to_uv = engine._frame(run)[0]
    us = [to_uv(g.x, g.y)[0] for g in d.glyphs]
    if not us:
        return []
    g = d.glyphs[-1]
    if d.size_used < run.size:
        last = us[-1] + engine.advance(fitz.Font(fontbuffer=g.piece.font_bytes), g.ch, g.size) * g.hscale
    elif d.room.align in ("left", "start"):         # not moved
        last = d.ends[-1]
    else:
        last = us[0] + d.new_width
    return list(zip(us, us[1:] + [last]))           # a glyph starts where the one before it ends


def _laid_out(run: engine.Run, d: engine.Decision) -> engine.Run | None:
    """The run that writing d over `run` leaves, without writing it."""
    to_uv, to_xy = engine._frame(run)
    sp = run.spans[0]
    us, vs = zip(*(to_uv(x, y) for x in (sp.bbox[0], sp.bbox[2]) for y in (sp.bbox[1], sp.bbox[3])))
    v = to_uv(*sp.origin)[1]
    above, below = (min(vs) - v) / sp.size, (max(vs) - v) / sp.size
    spans: list[engine.Span] = []
    for g, (u, end) in zip(d.glyphs, _extents(run, d)):
        v = to_uv(g.x, g.y)[1]
        (x0, y0), (x1, y1) = to_xy(u, v + above * g.size), to_xy(end, v + below * g.size)
        box = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        look = (g.piece.font, g.size, g.color, g.hscale)
        if not spans or (spans[-1].font, spans[-1].size, spans[-1].color, spans[-1].hscale) != look:
            spans.append(engine.Span("", *look[:3], box, (g.x, g.y), [], [], g.hscale))
        s = spans[-1]
        s.text += g.ch
        s.chars.append((g.ch, (g.x, g.y), box))
        s.strokes.append(g.stroke)
        s.bbox = tuple(f(p, q) for f, p, q in zip((min, min, max, max), s.bbox, box))
    if not any(s.text.strip() for s in spans):
        return None
    return dataclasses.replace(run, spans=spans)


def _find(runs, bbox):
    for r in runs:
        if _same(r.bbox, bbox):
            return r
    raise Conflict("这段文字的位置变了，请在页面上重新点一下它")


class Session:
    def __init__(self, path: Path, raw: bytes | None = None):
        self.id = uuid.uuid4().hex[:8]
        self.draft_id = self.id          # 恢复来的会话沿用原草稿的 id
        self.draft_ok = True
        self._peers: dict[int, list] = {}
        self._firsts: dict[str, Cell] = {}
        self._rooms: dict[tuple, engine.Room] = {}      # of cells on the original page
        self._orig: fitz.Document | None = None
        self.path = path
        # Read once. Every replay and /save's comparison start from these bytes, so another
        # program replacing the file cannot put the operations on a different version of it.
        self.raw = path.read_bytes() if raw is None else raw
        self.origin_sha = drafts.sha256(self.raw)
        self.source_sha: dict[str, str] = {}
        self.opened_seq = 0                  # 每次打开 / 恢复时刷新：home 的 current
        orig = self.original()
        self.pages = orig.page_count
        self.cache = engine.FontCache(orig, font_index())   # built once, shared by every replay
        orig.close()
        self.ops: list = []                    # Edit | AddOp | SigOp | FieldOp | PageOp, in the order made
        self.sources: dict[str, pages.Source] = {}   # other PDFs whose pages were inserted
        self.out_path: Path = engine.output_path(str(path))   # "save as" moves it for the rest of the session
        self.written: dict[str, tuple[int, int]] = {}  # path -> file_stamp right after this session wrote it
        self.saved_ops: list = []              # copy of self.ops when last written with every check passed
        self.saved_file: tuple | None = None   # that file: (path, file_stamp)
        self.base = self.build_base()
        self.doc = None
        self.refresh_live()

    @property
    def unsaved(self) -> bool:
        """The operations are not the ones in the last good file (or, before any, not none).
        Compared by content, so it also holds after a draft was resumed.
        Once that file is found changed or gone they are in no file, until the next good write."""
        if self.saved_file:
            path, stamp = self.saved_file
            try:
                same = engine.file_stamp(path) == stamp
            except OSError:
                same = False
            if not same:
                self.saved_ops, self.saved_file = [None], None      # [None]: matches no operations
        return drafts.ops_key(self.ops, SIGNATURES) != drafts.ops_key(self.saved_ops, SIGNATURES)

    @property
    def edits(self) -> list[Edit]:
        return [o for o in self.ops if isinstance(o, Edit)]

    @property
    def overlays(self) -> list:
        return [o for o in self.ops if isinstance(o, (AddOp, SigOp, FieldOp))]

    @property
    def page_ops(self) -> list[pages.PageOp]:
        return [o for o in self.ops if isinstance(o, pages.PageOp)]

    @property
    def layout(self) -> list[pages.Slot]:
        return pages.replay(self.pages, self.page_ops)

    def close(self) -> None:
        self.doc.close()
        self.base.close()
        if self._orig is not None:
            self._orig.close()
        for src in self.sources.values():
            src.doc.close()

    def original(self) -> fitz.Document:
        """The original as it was when it was opened."""
        return fitz.open("pdf", self.raw)

    def build_base(self) -> fitz.Document:
        doc = self.original()
        for e in self.edits:
            self.apply(doc, e)
        return doc

    def build(self) -> fitz.Document:
        """Original + every operation, in a fresh document (what /save writes)."""
        doc = self.build_base()
        for o in self.overlays:
            self.apply_overlay(doc, o)
        return doc

    def refresh_live(self) -> None:
        if self.doc is not None:
            self.doc.close()
        if not self.overlays:
            self.doc = fitz.open("pdf", self.base.tobytes())
            return
        doc = fitz.open("pdf", self.base.tobytes())
        for o in self.overlays:
            self.apply_overlay(doc, o)
        self.doc = doc

    def reload_fonts(self) -> None:
        """After fonts were installed: look them up again and replay every op with them."""
        orig = self.original()
        self.cache = engine.FontCache(orig, font_index())
        self._firsts.clear()
        orig.close()
        self.rebuild()

    def rebuild(self) -> None:
        self.base.close()
        self.base = self.build_base()
        self.refresh_live()

    def decide_add(self, doc, page: int, text: str, pl: overlay.Placement):
        runs = engine.list_runs(doc, page)
        return overlay.decide_add(doc, page, pl, text, engine.PageFontInfo(runs), self.cache, runs)

    def apply_overlay(self, doc, o) -> None:
        if isinstance(o, AddOp):
            d = self.decide_add(doc, o.page, o.text, o.place)
            if not d.ok:
                raise Conflict(_d3(d))
            overlay.add_text(doc, o.page, d)        # width is checked when the text is placed only
            o.result_bbox = d.bbox
            o.fonts = tuple({g.piece.font for g in d.glyphs if not g.ch.isspace()})
        elif isinstance(o, SigOp):
            overlay.add_signature(doc, o.page, o.rect, SIGNATURES[o.sig][0])
        elif isinstance(o, FieldOp):
            overlay.fill_field(doc, o.page, o.name, o.value, o.rect)

    def origin(self, page: int, bbox, before: Edit | None = None) -> Edit | None:
        """The edit that produced this run, if it is itself a replacement: it carries
        the original cell's width and text. before: only edits made before that one."""
        edits = self.edits
        if before is not None:
            edits = edits[:next((i for i, e in enumerate(edits) if e is before), len(edits))]
        for e in reversed(edits):
            if e.page == page and e.result_bbox and _same(e.result_bbox, bbox):
                return e
        return None

    def edit(self, page: int, bbox, text: str, shrink: bool = False, batch: str | None = None) -> Edit:
        """A new edit of this run. Re-editing a replacement keeps the original cell's text;
        apply gives it the room (Session.cell)."""
        prev = self.origin(page, bbox)
        return Edit(page, bbox, text, shrink, batch=batch, orig_text=prev.orig_text if prev else None)

    def cell(self, doc, run, runs, info=None, rules=None) -> Cell | None:
        """How the next edit of this run is set, and in how much room: the original
        cell's if it was edited before, less what the text beside it has taken since. That
        is looked up each time, as neighbours may have grown, shrunk or been undone.
        doc is the base copy, or a copy of it. None: nothing says how much room it has."""
        info = info or engine.PageFontInfo(runs)
        prev, first, wider = self.origin(run.page, run.bbox), None, None
        if prev is None:
            cell = Cell(run, info, engine.cell_room(doc, run, runs, rules, self.peers(run.page)))
        else:
            chain = self.chain(prev)
            first = self.first(chain)
            if any(e.old and e.page == run.page for e in self.edits):
                cell = self.again(chain, first, run, info)
                if cell is None:
                    return None
            else:       # the first edit's room, or the one since that tells where both ends were
                room = next((e.room for e in chain if e.room.align == "either"), chain[0].room)
                cell = Cell(run, info, room)
                if first and (freed := self.freed(doc, room, first, run, runs, rules)):
                    wider = Cell(run, info, freed)
                    self._limit(wider, first, run, runs)
                    wider.narrow()
        self._limit(cell, first or run, run, runs)
        cell.narrow()
        return wider if wider and _wider(wider.room, cell.room) else cell

    def freed(self, doc, room, first, run, runs, rules) -> engine.Room | None:
        """More than `room`, if text beside the cell took some of it before the first edit and
        has gone since: what the cell has in the original, as far as the page has it free now,
        measured as if the cell were edited for the first time."""
        peers = self.peers(run.page)
        key = (first.page, tuple(first.bbox))
        if key not in self._rooms:
            self._rooms[key] = engine.cell_room(self.orig, first, peers, rules)
        was = self._rooms[key]
        if was.align not in (room.align, "either") or not _wider(was, room):
            return None
        there = [first if _same(r.bbox, run.bbox) else r for r in runs]
        now = engine.cell_room(doc, first, there, rules, peers)
        if now.align != was.align:
            return None
        width, near = (max(r, min(w, n)) for r, w, n in zip(_reach(room), _reach(was), _reach(now)))
        return engine.Room(width, was.align, was.anchor and (near, *was.anchor[1:]))

    def chain(self, last: Edit) -> list[Edit]:
        """The edits of one cell up to `last`, first one first."""
        chain = [last]
        while prev := self.origin(last.page, chain[0].bbox, before=chain[0]):
            chain.insert(0, prev)
        return chain

    def first(self, chain: list[Edit]) -> engine.Run | None:
        """The cell as it is in the original."""
        return next((r for r in self.peers(chain[0].page) if _same(r.bbox, chain[0].bbox)), None)

    def again(self, chain: list[Edit], first, run, info) -> Cell | None:
        """A cell edited before, on a page with edits from an old draft. Those edits measured
        and placed text by other rules, so what they stored says nothing about the room now:
        it is measured on the original page."""
        if chain[-1].old:
            cell = self.remade(chain)
            return dataclasses.replace(cell) if cell else None
        peers = self.peers(run.page)
        return Cell(run, info, engine.cell_room(self.orig, first, peers, peers=peers) if first else chain[-1].room)

    def remade(self, chain: list[Edit]) -> Cell | None:
        """What an old draft's edits of one cell would have left, had this version made them:
        laid out one over the other from the original cell, in memory. The next edit goes over
        this, so it comes out as if the draft had been made by this version; the page itself
        keeps what the old edits put there. A step that does not fit today is left out.
        None: the cell is not in the original. Says nothing about other cells, so it is kept."""
        run = self.first(chain)
        if run is None:
            return None
        key = drafts.ops_key(chain)
        if key not in self._firsts:
            peers = self.peers(run.page)
            info, room = engine.PageFontInfo(peers), engine.cell_room(self.orig, run, peers, peers=peers)
            for e in chain:
                d = engine.decide(self.orig, run, e.text, info, self.cache, room=room, shrink=e.shrink)
                if d.ok and (d.fits or e.shrink):
                    run = _laid_out(run, d) or run
            self._firsts[key] = Cell(run, info, room)
        return self._firsts[key]

    def _limit(self, cell: Cell, first, now, runs) -> None:
        """Set cell.left / right from the text beside it. first: the cell in the original;
        now: the run on the page. Text no edit has touched is in the measured room already.
        Text that is not wider than now may always stay where it is, unless it is on top of
        other text already."""
        to_uv = engine._frame(first)[0]

        def box(b):
            pts = [to_uv(x, y) for x in (b[0], b[2]) for y in (b[1], b[3])]
            us, vs = zip(*pts)
            return min(us), max(us), min(vs), max(vs)

        a, b, v0, v1 = box(engine._visible(first).bbox)
        now_a, now_b = box(engine._visible(now).bbox)[:2]
        # An old draft's page is measured afresh, and keeps the distance cell_room keeps. On any
        # other page only what would be written over counts: text may come close, as before.
        old = any(e.old and e.page == first.page for e in self.edits)
        # Text on top of this one is on the side the next text grows to.
        middle = sum(box(now.bbox)[:2]) / 2
        if not old:
            middle = {"right": now_b, "left": now_a, "start": now_a}.get(cell.room.align, middle)

        def beside(boxed):
            """Half of the lower of the two is level with the other: also text that was shrunk."""
            return min(v1, boxed[3]) - max(v0, boxed[2]) > engine.SAME_LINE * min(v1 - v0, boxed[3] - boxed[2])
        peers = self.peers(first.page)
        was = [q for q in (box(r.bbox) for r in peers if not _same(r.bbox, first.bbox)) if beside(q)]
        was_left = max((q[1] for q in was if q[0] + q[1] < a + b), default=-math.inf)
        was_right = min((q[0] for q in was if q[0] + q[1] >= a + b), default=math.inf)

        def before(end, free):
            """Text on the left ends here; as far as `free` nothing needs to be kept clear."""
            free = min(free, now_a) if end <= now_a + 0.05 else free
            cell.left = max(cell.left, free, end + engine.FIT_TOL)      # Cell.holds gives that back

        def after(start, far, near):
            if start >= now_b - 0.05:
                far, near = max(far, now_b), max(near, now_b)
            stop = start - engine.FIT_TOL
            cell.right, cell.right_near = min(cell.right, far, stop), min(cell.right_near, near, stop)
        for r in runs:
            q = box(r.bbox)
            if _same(r.bbox, now.bbox) or not beside(q) or \
                    self.origin(r.page, r.bbox) is None and any(_same(r.bbox, p.bbox) for p in peers):
                continue
            # As engine.cell_room and available_width keep clear of it. Where it was no
            # farther away at first, the original text's own place is still free.
            apart = engine.APART_EM * max(first.size, *(sp.size for sp in r.spans)) + engine.FIT_TOL
            if not old:
                before(q[1], q[1]) if q[0] + q[1] < 2 * middle else after(q[0], q[0], q[0])
            elif q[0] + q[1] < 2 * middle:
                before(q[1], min(q[1] + apart, a) if q[1] <= was_left + engine.PEER_TOL else q[1] + apart)
            else:
                far, near = q[0] - apart, q[0] - engine.SPACE_EM * first.size
                if q[0] >= was_right - engine.PEER_TOL:
                    far, near = max(far, b), max(near, b)
                after(q[0], far, near)
        for o in self.ops:                      # added text is not in the base copy, and never one run with it
            if isinstance(o, AddOp) and o.page == first.page and o.result_bbox and beside(q := box(o.result_bbox)):
                if q[0] + q[1] < 2 * middle:
                    before(q[1], q[1])
                else:
                    after(q[0], q[0], q[0])

    @property
    def orig(self) -> fitz.Document:
        """The original, to measure on: opened once, never changed."""
        if self._orig is None:
            self._orig = self.original()
        return self._orig

    def peers(self, page: int) -> list:
        """The original page's runs, which tell how a cell is aligned: edits to the other
        cells, one by one or in one find and replace, must not change the answer."""
        if page not in self._peers:
            self._peers[page] = engine.list_runs(self.orig, page)
        return self._peers[page]

    def decide(self, doc, run, text: str, cell: Cell | None, shrink: bool = False):
        """engine.decide in what the cell has now. A text that does not keep clear of the
        text nearby does not fit, and nor does any where nothing says how much room there is."""
        if cell is None:
            cell = Cell(run, engine.PageFontInfo([run]), engine.Room(0.0))
        d = engine.decide(doc, cell.run, text, cell.info, self.cache, room=cell.room,
                          shrink=shrink and cell.room.width > 0)
        d.fits = d.fits and cell.holds(d)
        return d

    def apply(self, doc, e: Edit) -> float:
        runs = engine.list_runs(doc, e.page)
        run = _find(runs, e.bbox)
        if e.room is None:
            cell = self.cell(doc, run, runs)
            d = self.decide(doc, run, e.text, cell, e.shrink)
            e.room = d.room
            shrunk = e.shrink and cell is not None and cell.holds(d)
        else:                           # made before: the page is as it was then, and so is its room
            prev = None if e.old else self.origin(e.page, e.bbox, before=e)
            cell = self.remade(self.chain(prev)) if prev and prev.old else None
            over, info = (cell.run, cell.info) if cell else (run, engine.PageFontInfo(runs))
            d = engine.decide(doc, over, e.text, info, self.cache, room=e.room, shrink=e.shrink)
            shrunk = e.shrink
        if e.orig_text is None:
            e.orig_text = run.text
        if not d.ok:
            raise Conflict(_d3(d))
        if not d.fits and not shrunk:
            raise Conflict(D4)
        return self._write(doc, e, run, d)

    def _write(self, doc, e: Edit, run, d) -> float:
        e.removed, e.glyphs = engine.run_chars(doc, run), d.glyphs
        try:
            used = engine.replace_run(doc, run, d)
        except engine.CannotErase:
            raise TooClose(TOO_CLOSE) from None
        new = engine.run_after(doc, run, d)
        e.result_bbox = new.bbox if new else None
        return used

    def live(self) -> list[Edit]:
        """What should be on the page now: an edit re-edited later is superseded."""
        return [e for i, e in enumerate(self.edits)
                if not any(f.page == e.page and e.result_bbox and _same(f.bbox, e.result_bbox)
                           for f in self.edits[i + 1:])]

    def live_edits(self) -> list[engine.TextEdit]:
        """Every piece of text that must be searchable in the saved file."""
        out = [engine.TextEdit(e.page, e.text, e.result_bbox or e.bbox) for e in self.live()]
        out += [engine.TextEdit(o.page, o.text, o.result_bbox) for o in self.overlays
                if isinstance(o, AddOp) and o.result_bbox]
        return out

    def is_edited(self, page: int, bbox) -> bool:
        return any(e.page == page and e.result_bbox and _same(e.result_bbox, bbox) for e in self.edits)


SESSIONS: dict[str, Session] = {}


# Ops come back from a draft as the same dataclasses they were made of.  Only
# these classes are rebuilt, so a draft cannot name anything else.
DRAFT_TYPES = {
    cls.__name__: cls for cls in
    (Edit, AddOp, SigOp, FieldOp, pages.PageOp, pages.Slot, engine.Run, engine.Span,
     overlay.Placement)
}


def _used_sources(ops: list) -> set[str]:
    """The inserted PDFs these operations need. An undone insert needs none."""
    return {sl.src for o in ops if isinstance(o, pages.PageOp) for sl in o.slots
            if sl.src not in (pages.ORIG, pages.BLANK)}


def _draft_data(s: Session) -> dict:
    return {
        "version": drafts.VERSION,
        "path": str(s.path),
        "sha256": s.origin_sha,
        "saved_at": int(time.time()),
        "ops": drafts.encode(s.ops),
        "save_ops": drafts.encode(s.saved_ops),
        "saved_file": None if s.saved_file is None else [s.saved_file[0], [int(v) for v in s.saved_file[1]]],
        "signatures": {sig: {
            "png": base64.b64encode(SIGNATURES[sig][0]).decode(),
            "w": SIGNATURES[sig][1], "h": SIGNATURES[sig][2]}
            for sig in {o.sig for o in [*s.ops, *s.saved_ops]
                        if isinstance(o, SigOp) and o.sig in SIGNATURES}},
        "sources": {sid: {"path": str(s.sources[sid].path), "sha256": s.source_sha[sid]}
                    for sid in sorted(_used_sources(s.ops))},
        "out_path": str(s.out_path),
        "written": {p: [int(stamp[0]), int(stamp[1])] for p, stamp in s.written.items()},
    }


def _save_draft(s: Session) -> None:
    """Called inside LOCK after every change of the ops list, and after saves."""
    if data_dir is None:
        return
    try:
        if s.unsaved and s.ops:
            drafts.write_draft(data_dir, s.draft_id, _draft_data(s))
        else:
            drafts.delete_draft(data_dir, s.draft_id)
        s.draft_ok = True
    except Exception as ex:
        s.draft_ok = False
        log.info("draft for doc %s not written: %s", s.id, type(ex).__name__)


def _unsaved(s: Session) -> bool:
    """s.unsaved, for the routes that only ask.  A good save deleted the draft: when that
    file turns out to be changed or gone, the operations are in no file and need one again."""
    had = s.saved_file
    dirty = s.unsaved
    if had and s.saved_file is None:
        _save_draft(s)
    return dirty


def _drop_draft(s: Session) -> None:
    if data_dir is None:
        return
    try:
        drafts.delete_draft(data_dir, s.draft_id)
    except Exception as ex:
        log.info("draft for doc %s not deleted: %s", s.id, type(ex).__name__)


def _open_answer(s: Session) -> dict:
    """What /open and /draft/resume both return."""
    fonts = [{"name": name,
              "real_glyphs": len(s.cache.subset_chars.get(name, ())) if buf else None,
              # index lookup only; loading every full font here costs ~5 s, /check loads on demand
              "local": s.cache.index.find(name) is not None}
             for name, buf in s.cache.subset.items()]
    return {"doc_id": s.id, "path": str(s.path), "pages": s.pages, "fonts": fonts,
            "fields_total": overlay.count_fields(s.base),
            "layout": _layout_json(s),
            "edits": [{"page": o.page, "kind": _kind(o)} for o in s.ops], "unsaved": _unsaved(s),
            "drafts": drafts.list_drafts(data_dir,
                                         open_ids={x.draft_id for x in SESSIONS.values()},
                                         only_path=str(s.path))}


def _session(doc_id: str) -> Session:
    s = SESSIONS.get(doc_id)
    if not s:
        raise HTTPException(404, "这个文件已经不在打开状态，请重新点「打开」")
    return s


# --------------------------------------------------------- home & drafts ----

class DraftReq(BaseModel):
    id: str


class RevealReq(BaseModel):
    path: str


def _state_json(s: Session) -> dict:
    dirty = _unsaved(s)                     # first: it may write the draft draft_ok is about
    return {"doc_id": s.id, "name": s.path.name, "path": str(s.path), "dirty": dirty,
            "can_undo": bool(s.ops), "edits": len(s.ops), "draft_ok": s.draft_ok}


def _open_ids() -> set[str]:
    return {s.draft_id for s in SESSIONS.values()}


def _opened(s: Session) -> None:
    s.opened_seq = time.monotonic_ns()


def home() -> dict:
    """The home page: current document, recent files that are here, drafts."""
    with LOCK:
        current = max(SESSIONS.values(), key=lambda s: s.opened_seq, default=None)
        return {"current": None if current is None else {
                    "doc_id": current.id, "path": str(current.path), "name": current.path.name},
                "recents": drafts.existing_recents(data_dir),
                "drafts": drafts.list_drafts(data_dir, open_ids=_open_ids())}


def state(doc_id: str) -> dict:
    with LOCK:
        return _state_json(_session(doc_id))


def _draft_404() -> None:
    raise HTTPException(404, "没有这份没保存的修改")


def draft_discard(req: DraftReq) -> dict:
    with LOCK:
        if not drafts.valid_id(req.id) or data_dir is None:
            _draft_404()
        live = next((s for s in SESSIONS.values() if s.draft_id == req.id), None)
        if live is not None:
            raise HTTPException(404, "这份文件还开着，没有可以丢掉的草稿")
        try:
            existed = drafts.delete_draft(data_dir, req.id)
        except OSError:
            raise HTTPException(500, "没能删掉这份草稿，稍后再试")
        if not existed:
            _draft_404()
        return {"ok": True}


def _restore_draft(data: dict) -> Session:
    """Rebuild a session from a readable draft.  Raises HTTPException, keeping
    the draft on disk, when something the draft needs is gone or different."""
    path = Path(data["path"])
    if not path.is_file():
        raise HTTPException(404, f"原来的文件 {path.name} 找不到了，接不上上次的修改")
    try:
        raw = path.read_bytes()
    except OSError:
        raise HTTPException(404, f"原来的文件 {path.name} 找不到了，接不上上次的修改")
    if drafts.sha256(raw) != data.get("sha256"):
        raise HTTPException(409, f"原来的文件 {path.name} 已经变了，接不上上次的修改")
    try:
        ops = drafts.decode(data.get("ops") or [], DRAFT_TYPES)
        saved_ops = drafts.decode(data.get("save_ops") or [], DRAFT_TYPES)
    except Exception as ex:
        log.info("draft for %s cannot be decoded: %s", path.name, type(ex).__name__)
        raise HTTPException(409, "上次的修改套不回这份文件了，接不上，草稿还在")
    stored_sources = data.get("sources") or {}
    source_docs: dict[str, tuple[Path, object, str]] = {}
    try:
        for sid in _used_sources(ops):      # older drafts also list the ones of undone inserts
            rec = stored_sources.get(sid)
            if rec is None:
                raise HTTPException(409, "插入的 PDF 没有记下来，接不上上次的修改")
            sp = Path(rec.get("path", ""))
            if not sp.is_file():
                raise HTTPException(409, f"插入的 PDF {sp.name} 找不到了，接不上上次的修改")
            try:
                src_raw = sp.read_bytes()
                if drafts.sha256(src_raw) != rec.get("sha256"):
                    raise HTTPException(409, f"插入的 PDF {sp.name} 已经变了，接不上上次的修改")
                d = fitz.open("pdf", src_raw)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(409, f"插入的 PDF {sp.name} 打不开，接不上上次的修改")
            source_docs[sid] = (sp, d, rec.get("sha256", ""))
    except BaseException:
        for _, d, _ in source_docs.values():
            d.close()
        raise
    new_sigs: dict[str, str] = {}
    for old_id, rec in (data.get("signatures") or {}).items():
        try:
            png = base64.b64decode(rec["png"])
            w, h = int(rec["w"]), int(rec["h"])
        except Exception:
            for _, d, _ in source_docs.values():
                d.close()
            raise HTTPException(409, "签名图片存坏了，接不上上次的修改")
        new_id = uuid.uuid4().hex[:8]
        while new_id in SIGNATURES:
            new_id = uuid.uuid4().hex[:8]
        SIGNATURES[new_id] = (png, w, h)
        new_sigs[old_id] = new_id

    def close_sources():
        for _, d, _ in source_docs.values():
            d.close()

    try:
        for op in ops:
            if isinstance(op, SigOp) and op.sig in new_sigs:
                op.sig = new_sigs[op.sig]
        for op in saved_ops:
            if isinstance(op, SigOp) and op.sig in new_sigs:
                op.sig = new_sigs[op.sig]
        s = Session(path, raw)
    except HTTPException:
        for sid in new_sigs.values():
            SIGNATURES.pop(sid, None)
        close_sources()
        raise
    except Exception as ex:
        for sid in new_sigs.values():
            SIGNATURES.pop(sid, None)
        close_sources()
        log.info("draft for %s cannot be replayed: %s", path.name, type(ex).__name__)
        raise HTTPException(409, "上次的修改套不回这份文件了，接不上，草稿还在")
    for sid, (sp, d, sha) in source_docs.items():
        s.sources[sid] = pages.Source(sp, d)
        s.source_sha[sid] = sha
    try:
        s.ops = ops
        s.rebuild()
        s.draft_id = data.get("draft_id") or s.draft_id
        s.out_path = Path(data.get("out_path") or s.out_path)
        s.written = {str(p): (int(v[0]), int(v[1]))
                     for p, v in (data.get("written") or {}).items()}
        s.saved_ops = saved_ops
        if data.get("saved_file"):
            f, stamp = data["saved_file"]
            s.saved_file = (str(f), (int(stamp[0]), int(stamp[1])))
        elif saved_ops:                     # which file they are in was not noted: count on none
            s.saved_ops = [None]
        s.layout
    except Exception as ex:
        s.close()
        for sid in new_sigs.values():
            SIGNATURES.pop(sid, None)
        log.info("draft for %s cannot be replayed: %s", path.name, type(ex).__name__)
        raise HTTPException(409, "上次的修改套不回这份文件了，接不上，草稿还在")
    return s


def draft_resume(req: DraftReq) -> dict:
    with LOCK:
        if not drafts.valid_id(req.id) or data_dir is None:
            _draft_404()
        if any(s.draft_id == req.id for s in SESSIONS.values()):
            raise HTTPException(409, "这份文件已经开着了")
        try:
            data = drafts.read_draft(data_dir, req.id)
        except FileNotFoundError:
            _draft_404()
        except (OSError, ValueError, TypeError, KeyError):
            raise HTTPException(409, "这份没保存的修改读不懂了，接不上，草稿还在")
        if not isinstance(data, dict) or data.get("version") != drafts.VERSION:
            raise HTTPException(409, "这份没保存的修改读不懂了，接不上，草稿还在")
        data["draft_id"] = req.id
        try:
            s = _restore_draft(data)
        except HTTPException:
            raise
        except Exception as ex:
            log.info("draft %s cannot be read back: %s", req.id, type(ex).__name__)
            raise HTTPException(409, "这份没保存的修改读不懂了，接不上，草稿还在")
        SESSIONS[s.id] = s
        _opened(s)
        drafts.record_recent(data_dir, s.path)
        log.info("draft %s resumed as doc %s (%d ops)", req.id, s.id, len(s.ops))
        _save_draft(s)
        return _open_answer(s)


def _reveal(path: str) -> None:
    subprocess.run(["open", "-R", path])


def reveal(req: RevealReq) -> dict:
    with LOCK:
        if not any(str(p) == req.path for s in SESSIONS.values() for p in s.written):
            raise HTTPException(403, "只能显示这个软件自己写出的文件")
    _reveal(req.path)
    return {"ok": True}


def _record_write(s: Session, path) -> None:
    s.written[str(path)] = engine.file_stamp(str(path))


def _page(s: Session, n: int) -> int:
    if not 0 <= n < s.pages:
        raise HTTPException(404, f"没有第 {n + 1} 页，这个文件共 {s.pages} 页")
    return n


def _png(doc, page: int, dpi: int, clip=None) -> bytes:
    return doc[page].get_pixmap(dpi=dpi, clip=clip).tobytes("png")


# ----------------------------------------------------------------- api ----

class OpenReq(BaseModel):
    path: str = ""
    fresh: bool = False                    # drop this file's unsaved edits and start over
    token: str | None = None               # instead of path: a one-time token from issue_open_token


class RunReq(BaseModel):
    doc: str
    page: int
    run: int | None = None                 # index in the current /runs (convenience)
    bbox: list[float] | None = None        # the run's identity; wins over run
    text: str


class ReplaceReq(RunReq):
    shrink: bool = False


class DocReq(BaseModel):
    doc: str


class SaveReq(DocReq):
    overwrite: bool = False                # replace a file that was already on disk
    out_name: str | None = None            # "save as": a file name next to the original


app = FastAPI(title="pdf-rewrite")
# Only answer requests addressed to this machine (blocks DNS-rebinding pages).
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

FOREIGN = "只接受本机页面发起的请求"


def _self_origins(request: Request) -> tuple[str, str]:
    """The Origins our own page sends: http://127.0.0.1:<port> or http://localhost:<port>,
    with the port this server is actually listening on (the socket's, not the Host
    header's), so port 7789, or a test server on any port, works."""
    port = request.scope["server"][1]
    return f"http://127.0.0.1:{port}", f"http://localhost:{port}"


def _foreign(request: Request) -> bool:
    """Sent by some other page: an Origin that is not ours (incl. "null"), or cross-site."""
    origin = request.headers.get("origin")
    return ((origin is not None and origin not in _self_origins(request))
            or request.headers.get("sec-fetch-site") == "cross-site")


def require_local_origin(request: Request) -> None:
    """For the routes that pop up a dialog or rescan fonts: the Origin must be there and ours."""
    if request.headers.get("origin") is None or _foreign(request):
        raise HTTPException(403, FOREIGN)


# Routes that need require_local_origin (defined above this line), registered now.
app.get("/home")(home)
app.get("/state/{doc_id}")(state)
app.post("/draft/discard", dependencies=[Depends(require_local_origin)])(draft_discard)
app.post("/draft/resume", dependencies=[Depends(require_local_origin)])(draft_resume)
app.post("/reveal", dependencies=[Depends(require_local_origin)])(reveal)


# Registered after TrustedHostMiddleware, so in Starlette it is the outer one and
# runs first. Order does not change the result: a request with a bad Host is
# refused by TrustedHostMiddleware either way (400 when its Origin passes here,
# 403 here when it does not), and the Origin check does not read the Host.
@app.middleware("http")
async def block_foreign_posts(request: Request, call_next):
    """Writes from another page are refused; no Origin (scripts, curl) passes; GET is not checked."""
    if request.method not in ("GET", "HEAD") and _foreign(request):
        return JSONResponse({"detail": FOREIGN}, 403)
    return await call_next(request)


NO_FRAMING = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}


# Registered last, so it is the outermost middleware and also covers the 403 above
# and TrustedHostMiddleware's 400.
@app.middleware("http")
async def no_framing(request: Request, call_next):
    """No other page may show ours in a frame (clickjacking the 写入 / 删除 buttons)."""
    response = await call_next(request)
    response.headers.update(NO_FRAMING)
    return response


async def internal_error(request: Request, exc: Exception):
    """Uncaught errors are answered outside every middleware, so no_framing does not see them:
    give them the same headers here. Starlette re-raises afterwards, so uvicorn still logs the
    error (type and place, see _NoErrorText); the answer carries no details."""
    return JSONResponse({"detail": "这一步出了错，没有成功，请再试一次"}, 500, headers=NO_FRAMING)


app.add_exception_handler(Exception, internal_error)


def _bbox(s: Session, req: RunReq):
    if req.bbox is not None:
        return tuple(req.bbox)
    runs = engine.list_runs(s.base, req.page)
    if req.run is None or not 0 <= req.run < len(runs):
        raise HTTPException(422, "找不到要改的这段字，请重新点一下")
    return runs[req.run].bbox


# One-time open tokens. The menu bar's 「打开 PDF…」 opens /?open=<token>, and the page sends the
# token to POST /open, which swaps it for the path. A link from anywhere else (a web site, a mail,
# a redirect) cannot open a file: it has no token, and a token works only once and only for
# OPEN_TOKEN_TTL seconds.
OPEN_TOKEN_TTL = 300
_open_tokens: dict[str, tuple[str, float]] = {}    # token -> (path, expiry on time.monotonic())
_open_tokens_lock = threading.Lock()
# For the access-log mask: every token issued, used or not, until its expiry, and the
# 8-character pieces of those tokens (piece -> how many of them have it).
TOKEN_PIECE = 8
_issued_tokens: dict[str, float] = {}
_token_pieces: dict[str, int] = {}


def _pieces(token: str) -> set[str]:
    return {token[i:i + TOKEN_PIECE] for i in range(len(token) - TOKEN_PIECE + 1)}


def _has_token_piece(text: str) -> bool:
    """Whether text holds 8 characters in a row of a token issued in the last OPEN_TOKEN_TTL."""
    with _open_tokens_lock:
        return any(text[i:i + TOKEN_PIECE] in _token_pieces for i in range(len(text) - TOKEN_PIECE + 1))


def _forget_issued(token: str) -> None:
    """Drop a token and its pieces from what the log mask knows. Caller holds _open_tokens_lock."""
    if _issued_tokens.pop(token, None) is None:
        return
    for p in _pieces(token):
        if _token_pieces[p] == 1:
            del _token_pieces[p]
        else:
            _token_pieces[p] -= 1


def issue_open_token(path: str) -> str:
    now = time.monotonic()
    token = secrets.token_urlsafe(OPEN_TOKEN_BYTES)
    with _open_tokens_lock:
        for t in [t for t, (_, exp) in _open_tokens.items() if exp < now]:
            del _open_tokens[t]
        _open_tokens[token] = (path, now + OPEN_TOKEN_TTL)
        for t in [t for t, exp in _issued_tokens.items() if exp < now]:
            _forget_issued(t)
        _issued_tokens[token] = now + OPEN_TOKEN_TTL
        for p in _pieces(token):
            _token_pieces[p] = _token_pieces.get(p, 0) + 1
    return token


def _take_open_token(token: str) -> str | None:
    """The path of an unused, unexpired token; the token is used up either way, and is no longer
    kept for the log mask (a used token opens nothing). The access line of the request that used
    it is written after this: an open=<token> parameter there is still hidden by rule 1."""
    with _open_tokens_lock:
        entry = _open_tokens.pop(token, None)
        _forget_issued(token)
    if entry is None or entry[1] < time.monotonic():
        return None
    return entry[0]


@app.post("/open")
def open_doc(req: OpenReq):
    if req.token is not None:
        given = _take_open_token(req.token)
        if given is None:
            log.info("open token refused (unknown, used or expired)")
            raise HTTPException(410, "这次打开已经失效了，请重新点「打开 PDF」选一次文件")
        req = OpenReq(path=given, fresh=req.fresh)
    elif not req.path:
        raise HTTPException(422, "先选择一个 PDF 文件")
    path = Path(req.path).expanduser().resolve()
    if not path.is_file():
        raise HTTPException(404, f"找不到这个文件：{path}")
    with LOCK:
        s = next((s for s in SESSIONS.values() if s.path == path), None)
        if s is not None and req.fresh:
            log.info("open %s fresh: dropping doc %s (%d unsaved)", path, s.id, len(s.ops))
            SESSIONS.pop(s.id)
            _drop_draft(s)
            s.close()
            s = None
        if s is None:
            try:
                s = Session(path)
            except Exception as ex:
                log.info("open %s failed: %s", path, _where(ex))
                raise HTTPException(422, CANNOT_OPEN)
            SESSIONS[s.id] = s
        _opened(s)
        drafts.record_recent(data_dir, path)
        log.info("open %s -> doc %s (%d pages)", path, s.id, s.pages)
        return _open_answer(s)


@app.get("/page/{doc_id}/{n}.png")
def page_png(doc_id: str, n: int, dpi: int = 110):
    dpi = max(36, min(dpi, 300))
    with LOCK:
        s = _session(doc_id)
        png = _png(s.doc, _page(s, n), dpi)
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/runs/{doc_id}/{n}")
def runs(doc_id: str, n: int):
    with LOCK:
        s = _session(doc_id)
        runs = engine.list_runs(s.base, _page(s, n))
        rules, info = engine.page_rules(s.base[n]), engine.PageFontInfo(runs)
        out = []
        for r in runs:
            cell = s.cell(s.base, r, runs, info, rules)
            avail = cell.room.width if cell else 0.0
            out.append({"index": r.index, "text": r.text, "bbox": [round(v, 3) for v in r.bbox],
                        "fonts": r.fonts, "size": round(r.size, 2), "angle": r.angle,
                        "width": round(r.width, 2), "available_width": round(avail, 2),
                        "edited": s.is_edited(n, r.bbox)})
        return out


@app.post("/check")
def check(req: RunReq):
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        try:
            bbox = _bbox(s, req)
            runs = engine.list_runs(s.base, req.page)
            run = _find(runs, bbox)
            d = s.decide(s.base, run, req.text, s.cell(s.base, run, runs))
        except Conflict as ex:
            raise HTTPException(409, str(ex))
        return {"pieces": [{"text": p.text, "font": p.font, "source": p.source, "missing": p.missing,
                            "error": p.error} for p in d.pieces],
                "errors": d.errors,
                "new_width": round(d.new_width, 2), "box_width": round(d.box_width, 2),
                "available_width": round(d.box_width, 2), "width": round(run.width, 2),
                "kept": d.kept, "delta": round(d.delta, 2),
                "fits": d.fits, "ok": d.ok}


@app.post("/replace")
def replace(req: ReplaceReq):
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        bbox = _bbox(s, req)
        e = s.edit(req.page, bbox, req.text, req.shrink)
        try:
            used = s.apply(s.base, e)
        except Conflict as ex:
            if isinstance(ex, TooClose):   # the others are raised before the copy is touched
                s.rebuild()
            raise HTTPException(409, str(ex))
        except Exception as ex:        # a half-applied edit must not stay in the copy
            s.rebuild()
            log.error("replace failed, working copy rebuilt: %s", _where(ex))
            raise HTTPException(500, "这一处没有改成，其他修改都还在")
        s.ops.append(e)
        r = fitz.Rect(bbox) | fitz.Rect(e.result_bbox or bbox)     # right-aligned text grows to the left
        clip = fitz.Rect(r.x0 - PREVIEW_PAD, r.y0 - PREVIEW_PAD, r.x1 + PREVIEW_PAD, r.y1 + PREVIEW_PAD)
        clip &= s.doc[req.page].rect
        before = _png(s.doc, req.page, PREVIEW_DPI, clip)          # s.doc: still without this edit
        s.refresh_live()
        _save_draft(s)
        # Lengths only: cell text can contain private information.
        log.info("replace doc %s page %d: %d -> %d chars", s.id, e.page, len(e.orig_text or ""), len(e.text))
        after = _png(s.doc, req.page, PREVIEW_DPI, clip)
        return {"before_png_b64": base64.b64encode(before).decode(),
                "after_png_b64": base64.b64encode(after).decode(),
                "size_used": round(used, 2), "bbox": e.result_bbox, "edits": len(s.ops), "unsaved": s.unsaved}


@app.post("/undo")
def undo(req: DocReq):
    with LOCK:
        s = _session(req.doc)
        if not s.ops:
            raise HTTPException(409, "没有可以撤回的修改")
        o = s.ops.pop()
        n = 1
        batch = getattr(o, "batch", None)
        while batch and s.ops and getattr(s.ops[-1], "batch", None) == batch:
            s.ops.pop()
            n += 1
        log.info("undo doc %s page %d: %s x%d", s.id, o.page, _kind(o), n)
        if isinstance(o, Edit):
            s.rebuild()
        elif not isinstance(o, pages.PageOp):   # a page op only changes the layout
            s.refresh_live()
        _save_draft(s)
        undone = {"page": o.page, "kind": _kind(o), "text": _label(o)}
        if batch:
            undone.update(kind="replace_all", count=n, text=f"查找替换（{n} 格）")
        return {"undone": undone, "edits": len(s.ops), "unsaved": s.unsaved, "layout": _layout_json(s)}


@app.post("/save")
def save(req: SaveReq):
    with LOCK:
        return _save(_session(req.doc), req.overwrite, req.out_name)


def _out_path(s: Session, out_name: str | None) -> Path:
    """The main file this write goes to: out_name (a bare file name, always
    next to the original) or the session's current output path."""
    if out_name is None:
        return s.out_path
    name = out_name.strip()
    try:
        name.encode("utf-8")                # lone surrogates from JSON "\ud800" cannot be a file name
        bad = False
    except UnicodeEncodeError:
        bad = True
    if (bad or not name or "/" in name or "\\" in name
            or any(ord(c) < 32 or 0x7f <= ord(c) < 0xa0 for c in name)   # control characters, \0 \n ...
            or name.startswith(".") or not name.lower().endswith(".pdf")):
        raise HTTPException(422, "新文件的名字不能用，要以 .pdf 结尾，不能带斜杠")
    out = s.path.with_name(name)
    if out == s.path or engine.same_file(out, s.path):
        raise HTTPException(422, "不能写到原件上")
    return out


def _targets(s: Session, ranges: list | None, out: Path | None = None) -> list[Path]:
    """Every file this write creates: the main file, plus the parts when splitting."""
    out = out or s.out_path
    return [out] + (pages.part_paths(str(out), ranges) if ranges else [])


def _check_names(targets: list[Path]) -> None:
    """422 (not a 500 from the file system) for a name that is too long."""
    long = [p.name for p in targets if not engine.name_fits(p)]
    if long:
        raise HTTPException(422, f"文件名太长：{long[0][:40]}…，换一个短一点的名字")


def _suggest(s: Session, ranges: list | None, base: Path | None = None) -> str:
    """The first <base stem>-N.pdf that fits, and whose parts (when splitting) are
    all free and fit too. base is the name this write asked for. "" when no
    such name can be made (the folder's path leaves no room)."""
    base = base or s.out_path
    parts = pages.part_paths(str(base), ranges) if ranges else []
    reserve = max((len(os.fsencode(p.name)) - len(os.fsencode(base.name)) for p in parts), default=0)
    try:
        cand = engine.next_free(base, reserve)
        while any(engine.exists(p) for p in _targets(s, ranges, cand)):
            cand = engine.next_free(cand, reserve)
    except engine.NameTooLong:
        return ""
    return str(cand)


def _ours(s: Session, p: Path) -> bool:
    """Written by this session and not changed since (same size and mtime)."""
    try:
        return s.written.get(str(p)) == engine.file_stamp(str(p))
    except OSError:
        return False


def _guard(s: Session, targets: list[Path], overwrite: bool, ranges: list | None = None) -> None:
    """409 when a target was already on disk and is not this session's own unchanged file."""
    if overwrite:
        return
    exists = [str(p) for p in targets if engine.exists(p) and not _ours(s, p)]
    if exists:
        log.info("save doc %s: exists conflict %s", s.id, ", ".join(Path(p).name for p in exists))
        raise HTTPException(409, detail={"exists": exists, "suggestion": _suggest(s, ranges, targets[0])})


def _replace_ok(s: Session, p: Path, overwrite: bool) -> bool | tuple[int, int]:
    """How a write may treat p (engine.write_file): True if the user said
    overwrite; this session's stamp if p is our own unchanged file (replaced
    only if still unchanged right before the write); otherwise False."""
    if overwrite:
        return True
    return s.written[str(p)] if _ours(s, p) else False


def _save(s: Session, overwrite: bool = False, out_name: str | None = None,
          ranges: list | None = None) -> dict:
    out_p = _out_path(s, out_name)
    targets = _targets(s, ranges, out_p)
    _check_names(targets)
    _guard(s, targets, overwrite, ranges)   # before the replay: a conflict costs nothing
    # Decided now, not after the replay: only a file the user agreed to overwrite, or
    # this session's own unchanged one (checked again right before the write), is
    # replaced. Anything else is created with os.link, so a file another program
    # makes or changes during the replay still gives 409.
    replace_ok = _replace_ok(s, out_p, overwrite)
    layout = s.layout
    where = pages.positions_of(layout)          # original page -> page in the saved file
    doc = s.build()                 # fresh replay: save_as_new subsets fonts in place
    try:
        pages.assemble(doc, layout, s.sources)
        saved = engine.save_as_new(doc, str(s.path), out=str(out_p), overwrite=replace_ok, edits=[
            dataclasses.replace(e, page=where[e.page]) for e in s.live_edits() if e.page in where])
    except engine.OutputExists as ex:
        log.info("save doc %s: exists conflict %s (created or changed meanwhile)", s.id, out_p.name)
        raise HTTPException(409, detail={"exists": ex.paths, "suggestion": _suggest(s, ranges, out_p)})
    finally:
        doc.close()
    out = saved.path
    stamp = s.written[str(out)] = engine.file_stamp(out)
    if out_p != s.out_path:                 # only once the file is really there
        log.info("save doc %s as %s", s.id, out_p.name)
        s.out_path = out_p                  # later writes of this session go here too
    if overwrite:
        log.info("save doc %s: overwrite allowed for %s", s.id, out_p.name)
    # What the saved file should look like without the edits: the original as it was
    # opened, rearranged the same way when pages were moved, added or removed.
    moved = not pages.is_identity(layout, s.pages)
    fd, ref = tempfile.mkstemp(suffix=".pdf")        # this temporary PDF is deleted below
    os.close(fd)
    try:
        if moved:
            r = s.original()
            pages.assemble(r, layout, s.sources)
            r.save(ref, garbage=3, deflate=True)
            r.close()
        else:
            Path(ref).write_bytes(s.raw)
        c = compare(ref, out)
        touched: dict[int, list] = {}
        for e in s.edits:                   # all of them, in order: build() replayed them all
            if e.page in where:
                touched.setdefault(where[e.page], []).append((e.removed, e.glyphs))
        kept = engine.verify_kept(ref, out, touched, {o.name for o in s.overlays if isinstance(o, FieldOp)})
        fonts = engine.verify_fonts(ref, out, kept, {f for o in s.overlays if isinstance(o, AddOp) and o.page in where
                                                     for f in o.fonts})
    finally:
        os.unlink(ref)
    # Pages whose text really changed must differ; a cell edited back to its
    # original text may render identically, so its page is allowed but not required.
    live = s.live()
    expected = {e.page for e in live if e.text.strip() != (e.orig_text or "").strip()}
    allowed = {e.page for e in live}
    ov_pages = {o.page for o in s.overlays}
    expected = sorted(where[p] for p in expected | ov_pages if p in where)
    allowed = sorted(where[p] for p in allowed | ov_pages if p in where)
    cmp_ok = c.within(expected, allowed)
    checks = _check_overlays(s, out, where)
    ok = fonts.ok and cmp_ok and saved.search_ok and kept.ok and not checks["failures"]
    # A copy: replays change the operations.  A bad file on disk matches no operations.
    s.saved_ops = drafts.decode(drafts.encode(s.ops), DRAFT_TYPES) if ok else [None]
    s.saved_file = (str(out), stamp) if ok else None
    if not cmp_ok:
        log.info("save doc %s compare: %s", s.id, "; ".join(c.lines))    # pages and boxes, no text
    log.info("save %s ok=%s fonts_unchanged=%s search=%s kept=%s overlays=%s changed=%s expected=%s pages=%d",
             out, ok, fonts.ok, saved.search_ok, kept.ok, not checks["failures"], c.changed, expected,
             len(layout))
    _save_draft(s)
    return {"path": out, "ok": ok,       # the file stays on disk even when ok is false
            "unsaved": s.unsaved,
            "pages": len(layout), "layout_changed": moved,
            "kept": {"ok": kept.ok, "checked": kept.checked, "failures": kept.failures},
            "overlays": checks,
            # unchanged: for the text nobody edited, and no font new to the file. removed ones
            # (nothing uses them any more) are for information.
            "fonts_unchanged": fonts.ok, "fonts_failures": fonts.failures,
            "fonts_added": fonts.added, "fonts_removed": fonts.removed,
            "search": {"ok": saved.search_ok, "checked": saved.searched,
                       "failures": saved.search_failures},
            "compare": {"changed_pages": c.changed, "expected_pages": expected,
                        "allowed_pages": allowed, "ok": cmp_ok, "lines": c.lines,
                        "against": "original, pages rearranged" if moved else "original"}}


def _check_overlays(s: Session, path: str, where: dict[int, int]) -> dict:
    """Signatures are images at their rects; field values read back as set.
    Overlays on deleted pages are not in the file and are not checked."""
    failures, approx = [], []
    d = fitz.open(path)
    n = 0
    try:
        last: dict[tuple, FieldOp] = {}
        for o in s.overlays:
            if isinstance(o, AddOp) or o.page not in where:
                continue
            n += 1
            if isinstance(o, SigOp) and not overlay.has_image_at(d, where[o.page], o.rect):
                failures.append(f"第 {where[o.page] + 1} 页的签名没有写进去")
            elif isinstance(o, FieldOp):
                last[(o.page, o.name, o.rect)] = o
        for o in last.values():
            got = overlay.field_value(d, where[o.page], o.name, o.rect)
            want = bool(o.value) if isinstance(o.value, bool) else str(o.value)
            if got != want:
                failures.append(f"第 {where[o.page] + 1} 页的「{o.name}」读出来是 {got!r}，和填的不一样")
            if o.approximate:
                approx.append(o.name)
    finally:
        d.close()
    return {"checked": n, "failures": failures, "approximate_fields": approx}


def _kind(o) -> str:
    return {Edit: "replace", AddOp: "add", SigOp: "signature", FieldOp: "field",
            pages.PageOp: "page"}[type(o)]


def _label(o) -> str:
    if isinstance(o, (Edit, AddOp)):
        return o.text
    if isinstance(o, FieldOp):
        return f"{o.name} = {o.value}"
    if isinstance(o, pages.PageOp):
        return o.label
    return "签名"


def _crop(doc, page: int, rect) -> bytes:
    r = fitz.Rect(rect)
    clip = fitz.Rect(r.x0 - PREVIEW_PAD, r.y0 - PREVIEW_PAD, r.x1 + PREVIEW_PAD, r.y1 + PREVIEW_PAD)
    return _png(doc, page, PREVIEW_DPI, clip & doc[page].rect)


def _push_overlay(s: Session, o, rect) -> dict:
    """Append an overlay, refresh the live copy, return before/after crops of rect."""
    before = _crop(s.doc, o.page, rect)
    s.ops.append(o)
    try:
        s.refresh_live()
    except Exception as ex:
        s.ops.pop()
        s.refresh_live()
        if isinstance(ex, Conflict):
            raise HTTPException(409, str(ex))
        log.error("%s failed: %s", _kind(o), _where(ex))
        raise HTTPException(500, "这一步没有成功，其他修改都还在")
    after = _crop(s.doc, o.page, getattr(o, "result_bbox", None) or rect)
    log.info("%s doc %s page %d", _kind(o), s.id, o.page)   # omit PDF content from the log
    _save_draft(s)
    return {"before_png_b64": base64.b64encode(before).decode(),
            "after_png_b64": base64.b64encode(after).decode(),
            "op": len(s.ops) - 1, "edits": len(s.ops), "unsaved": s.unsaved}


@app.get("/items/{doc_id}/{n}")
def items(doc_id: str, n: int):
    """Overlays on page n (new text, signatures, field values), with their op index."""
    with LOCK:
        s = _session(doc_id)
        _page(s, n)
        out = []
        for i, o in enumerate(s.ops):
            if not isinstance(o, (AddOp, SigOp, FieldOp)) or o.page != n:
                continue
            rect = o.result_bbox if isinstance(o, AddOp) else o.rect
            out.append({"op": i, "kind": _kind(o), "label": _label(o),
                        "bbox": [round(v, 2) for v in rect] if rect else None})
        return out


class AddReq(BaseModel):
    doc: str
    page: int
    x: float
    y: float                               # the click; /add/check says where the baseline went
    text: str
    size: float | None = None
    style_bbox: list[float] | None = None  # copy the look of this run instead of the nearest


def _placement(s: Session, req: AddReq) -> overlay.Placement:
    pl = overlay.place(s.doc, req.page, req.x, req.y, engine.list_runs(s.base, req.page),
                       req.style_bbox, req.size)
    if pl is None:
        raise HTTPException(409, "这一页没有文字可以参照字体，不能加字")
    return pl


@app.post("/add/check")
def add_check(req: AddReq):
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        pl = _placement(s, req)
        d = s.decide_add(s.doc, req.page, req.text, pl)
        return {"x": round(pl.x, 2), "y": round(pl.y, 2), "size": round(pl.size, 2), "snapped": pl.snapped,
                "style": {"text": pl.style.text, "bbox": [round(v, 3) for v in pl.style.bbox],
                          "fonts": pl.style.fonts},
                "errors": d.errors,
                "pieces": [{"text": p.text, "font": p.font, "source": p.source, "missing": p.missing,
                            "error": p.error}
                           for p in d.pieces],
                "new_width": round(d.width, 2), "available_width": round(d.available, 2),
                "bbox": [round(v, 2) for v in d.bbox], "fits": d.fits, "ok": d.ok}


@app.post("/add")
def add(req: AddReq):
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        if not req.text.strip():
            raise HTTPException(422, "先填要加的文字")
        pl = _placement(s, req)
        d = s.decide_add(s.doc, req.page, req.text, pl)
        if not d.ok:
            raise HTTPException(409, _d3(d))
        if not d.fits:
            raise HTTPException(409, D4)
        return _push_overlay(s, AddOp(req.page, req.text, pl), d.bbox)


class SigUpload(BaseModel):
    data_url: str | None = None            # drawn in the browser (PNG)
    path: str | None = None                # picked on disk
    remove_white: bool = True


def _store_sig(data: bytes, remove_white: bool) -> dict:
    try:
        png, w, h = overlay.clean_signature(data, remove_white)
    except Exception as ex:
        raise HTTPException(422, f"不能用作签名的图片：{ex}")
    sid = uuid.uuid4().hex[:8]
    SIGNATURES[sid] = (png, w, h)
    return {"sig": sid, "w": w, "h": h, "png_b64": base64.b64encode(png).decode()}


@app.post("/sig/upload")
def sig_upload(req: SigUpload):
    if req.data_url:
        data = base64.b64decode(req.data_url.split(",", 1)[-1])
    elif req.path:
        p = Path(req.path).expanduser()
        if not p.is_file():
            raise HTTPException(404, f"找不到这个文件：{p}")
        data = p.read_bytes()
    else:
        raise HTTPException(422, "先写一个签名，或者选一张签名图片")
    return _store_sig(data, req.remove_white)


@app.post("/sig/pick", dependencies=[Depends(require_local_origin)])
def sig_pick(remove_white: bool = True):
    try:                                                   # not under LOCK: waits for the user
        path = pick_file('{"public.image"}', "选择签名图片（白底黑字的照片或扫描件）")
    except RuntimeError as ex:
        log.error("file dialog failed: %s", ex)
        raise HTTPException(500, "选文件的窗口没能打开，请再试一次")
    if not path:
        return {"sig": None}
    return _store_sig(Path(path).read_bytes(), remove_white)


class SigPlace(BaseModel):
    doc: str
    page: int
    sig: str
    x: float                               # top-left, pt
    y: float
    width: float = 120.0


@app.post("/sig/place")
def sig_place(req: SigPlace):
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        if req.sig not in SIGNATURES:
            raise HTTPException(404, "签名失效了（软件重新启动过），请重新写或重新选一次")
        _, w, h = SIGNATURES[req.sig]
        rect = overlay.fit_rect(req.x, req.y, max(10.0, min(req.width, 500.0)), w, h)
        if not fitz.Rect(rect) in s.doc[req.page].rect:
            raise HTTPException(409, "签名超出页面了，往里放一点或者缩小宽度")
        return _push_overlay(s, SigOp(req.page, rect, req.sig), rect)


@app.get("/fields/{doc_id}/{n}")
def fields(doc_id: str, n: int):
    with LOCK:
        s = _session(doc_id)
        out = []
        for f in overlay.list_fields(s.doc, _page(s, n)):
            out.append({"name": f.name, "kind": f.kind, "value": f.value, "options": f.options,
                        "rect": [round(v, 2) for v in f.rect], "readonly": f.readonly,
                        "font": f.font, "cjk_fallback": (f.font or "helv").lower() in overlay.BASE14})
        return out


class FieldReq(BaseModel):
    doc: str
    page: int
    name: str
    rect: list[float]
    value: str | bool


@app.post("/fields")
def fill(req: FieldReq):
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        try:
            approx = overlay.approximate(s.doc, req.page, req.name, req.value)
        except KeyError as ex:
            raise HTTPException(404, "找不到这个填写框，请重新打开文件再试") from ex
        r = _push_overlay(s, FieldOp(req.page, req.name, tuple(req.rect), req.value, approx), req.rect)
        r["approximate"] = approx
        return r


class RemoveReq(BaseModel):
    doc: str
    op: int


@app.post("/remove")
def remove(req: RemoveReq):
    """Take out one overlay (not necessarily the latest). Replacements: use /undo."""
    with LOCK:
        s = _session(req.doc)
        if not 0 <= req.op < len(s.ops) or not isinstance(s.ops[req.op], (AddOp, SigOp, FieldOp)):
            raise HTTPException(409, "这里只能删除加的字、签名和填的内容；改过的字请用「撤回最近一处」")
        o = s.ops.pop(req.op)
        s.refresh_live()
        _save_draft(s)
        log.info("remove doc %s page %d: %s", s.id, o.page, _kind(o))
        return {"removed": {"page": o.page, "kind": _kind(o)}, "edits": len(s.ops), "unsaved": s.unsaved}


# ------------------------------------------------------ find & replace ----

MAX_HITS = 500


class FindReq(BaseModel):
    doc: str
    query: str
    replacement: str = ""
    ignore_case: bool = False


class HitRef(BaseModel):
    page: int
    bbox: list[float]                      # the run's, as /find returned it
    start: int
    end: int


class FindPreviewReq(FindReq, HitRef):
    pass


class FindApplyReq(FindReq):
    hits: list[HitRef]


def _check_find(req: FindReq) -> None:
    if not req.query:
        raise HTTPException(422, "要查找的文字是空的")
    if req.replacement == req.query:
        raise HTTPException(422, "替换成的文字和查找的一样")


@app.post("/find")
def find(req: FindReq):
    """Every occurrence on the pages that will be saved, each checked as its own
    replacement (fonts, width) the way /check does. Nothing is changed."""
    _check_find(req)
    with LOCK:
        s = _session(req.doc)
        where = pages.positions_of(s.layout)
        out, truncated = [], False
        for page in sorted(where, key=where.get):           # in the order of the saved file
            runs = engine.list_runs(s.base, page)
            hits = findreplace.find(runs, req.query, req.ignore_case)
            if not hits:
                continue
            rules, info = engine.page_rules(s.base[page]), engine.PageFontInfo(runs)
            per_run: dict[tuple, list] = {}
            for h in hits:
                per_run.setdefault(h.bbox, []).append(h)
            together: dict[tuple, bool] = {}    # several hits in one run: do they fit replaced together?
            for bbox, hs in per_run.items():
                if len(hs) > 1:
                    new = findreplace.replaced(hs[0].run.text, [(h.start, h.end) for h in hs], req.replacement)
                    d = s.decide(s.base, hs[0].run, new, s.cell(s.base, hs[0].run, runs, info, rules))
                    together[bbox] = d.ok and d.fits
            for h in hits:
                if len(out) >= MAX_HITS:
                    truncated = True
                    break
                new = findreplace.replaced(h.run.text, [(h.start, h.end)], req.replacement)
                d = s.decide(s.base, h.run, new, s.cell(s.base, h.run, runs, info, rules))
                missing = sorted({c for p in d.pieces for c in p.missing if p.source == "none"})
                out.append({"page": page, "pos": where[page], "bbox": [round(v, 3) for v in h.bbox],
                            "rect": [round(v, 2) for v in h.rect()], "start": h.start, "end": h.end,
                            "context": findreplace.context(h.run.text, h.start, h.end), "new_text": new,
                            "status": "missing_font" if not d.ok else "ok" if d.fits else "too_wide",
                            "missing": missing, "fonts": sorted({p.font for p in d.pieces if p.source == "none"}),
                            "errors": d.errors,
                            "new_width": round(d.new_width, 2), "available_width": round(d.box_width, 2),
                            "same_run": len(per_run[h.bbox]), "together_fits": together.get(h.bbox, True),
                            "edited": s.is_edited(page, h.bbox)})
            if truncated:
                break
        log.info("find doc %s: %d hits on %d pages", s.id, len(out), len({h["page"] for h in out}))
        return {"hits": out, "truncated": truncated,
                "ok": sum(h["status"] == "ok" for h in out)}


@app.post("/find/preview")
def find_preview(req: FindPreviewReq):
    """Before / after crops of one hit replaced, on a scratch copy: nothing is kept."""
    _check_find(req)
    with LOCK:
        s = _session(req.doc)
        _page(s, req.page)
        try:
            run = _find(engine.list_runs(s.base, req.page), req.bbox)
        except Conflict:
            raise HTTPException(409, "这一格找不到了，请重新查找")
        if not findreplace.matches(run.text, req.start, req.end, req.query, req.ignore_case):
            raise HTTPException(409, "这一格的文字变了，请重新查找")
        e = s.edit(req.page, run.bbox, findreplace.replaced(run.text, [(req.start, req.end)], req.replacement))
        scratch = fitz.open("pdf", s.base.tobytes())
        try:
            s.apply(scratch, e)
            rect = fitz.Rect(run.bbox) | fitz.Rect(e.result_bbox or run.bbox)
            before, after = _crop(s.base, req.page, rect), _crop(scratch, req.page, rect)
        except Conflict as ex:
            raise HTTPException(409, str(ex))
        finally:
            scratch.close()
        return {"before_png_b64": base64.b64encode(before).decode(),
                "after_png_b64": base64.b64encode(after).decode(), "new_text": e.text}


@app.post("/find/replace")
def find_replace(req: FindApplyReq):
    """Replace the chosen hits. Hits in one run become one edit; a run whose edit
    fails (font, width, changed since /find) is skipped and reported, the rest
    are applied. All the edits form one batch: /undo takes them back together."""
    _check_find(req)
    with LOCK:
        s = _session(req.doc)
        groups: dict[tuple, list[tuple[int, int]]] = {}
        for h in req.hits:
            _page(s, h.page)
            groups.setdefault((h.page, tuple(h.bbox)), []).append((h.start, h.end))
        batch = uuid.uuid4().hex[:8]
        applied, skipped, cells = 0, [], 0
        for (page, bbox), spans in groups.items():
            spans = sorted(set(spans))

            def skip(reason):
                skipped.extend({"page": page, "bbox": list(bbox), "start": a, "end": b, "reason": reason}
                               for a, b in spans)
            try:
                run = _find(engine.list_runs(s.base, page), bbox)
            except Conflict:
                skip("这一格找不到了，请重新查找")
                continue
            if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])) or \
                    not all(findreplace.matches(run.text, a, b, req.query, req.ignore_case) for a, b in spans):
                skip("这一格的文字变了，请重新查找")
                continue
            e = s.edit(page, run.bbox, findreplace.replaced(run.text, spans, req.replacement), batch=batch)
            try:
                s.apply(s.base, e)
            except Conflict as ex:
                if isinstance(ex, TooClose):   # the others are raised before the copy is touched
                    s.rebuild()
                skip(str(ex) + ("（同一格几处一起换）" if len(spans) > 1 else ""))
                continue
            except Exception as ex:        # a half-applied edit must not stay in the copy
                s.rebuild()
                log.error("find/replace: one cell failed, working copy rebuilt: %s", _where(ex))
                skip("这一格没有改成，已跳过")
                continue
            s.ops.append(e)
            applied += len(spans)
            cells += 1
        s.refresh_live()
        _save_draft(s)
        # Counts only, to keep document text out of the log.
        log.info("find/replace doc %s: %d hits in %d cells, %d skipped", s.id, applied, cells, len(skipped))
        return {"applied": applied, "cells": cells, "skipped": skipped, "edits": len(s.ops), "unsaved": s.unsaved,
                "pages": sorted({p for (p, _), _ in groups.items()})}


# --------------------------------------------------------- page ops ----

def _layout_json(s: Session) -> list[dict]:
    touched = {o.page for o in s.ops if isinstance(o, (Edit, AddOp, SigOp, FieldOp))}
    out = []
    for i, sl in enumerate(s.layout):
        d = {"pos": i, "src": "orig" if sl.src == pages.ORIG else "blank" if sl.src == pages.BLANK else "file",
             "page": sl.page, "rotate": sl.rotate, "editable": sl.src == pages.ORIG}
        if sl.src == pages.ORIG:
            d["label"] = f"原第 {sl.page + 1} 页"
            d["edited"] = sl.page in touched
        elif sl.src == pages.BLANK:
            d["label"] = "空白页"
        else:
            d["label"] = f"{s.sources[sl.src].path.name} 第 {sl.page + 1} 页"
        out.append(d)
    return out


@app.get("/unsaved/{doc_id}")
def unsaved(doc_id: str):
    """Asked on a page turn and after a write that did not happen: is the last saved file still what it was?"""
    with LOCK:
        s = _session(doc_id)
        return {"edits": len(s.ops), "unsaved": _unsaved(s)}


@app.get("/layout/{doc_id}")
def layout(doc_id: str):
    with LOCK:
        s = _session(doc_id)
        return {"pages": _layout_json(s), "original_pages": s.pages,
                "changed": not pages.is_identity(s.layout, s.pages)}


@app.get("/thumb/{doc_id}/{pos}.png")
def thumb(doc_id: str, pos: int, dpi: int = 40):
    """One page of the layout as it will be saved: rotation included, edits included."""
    dpi = max(18, min(dpi, 300))
    with LOCK:
        s = _session(doc_id)
        lay = s.layout
        if not 0 <= pos < len(lay):
            raise HTTPException(404, f"没有第 {pos + 1} 页，现在共 {len(lay)} 页")
        png = pages.render(lay[pos], s.doc, s.sources, dpi)
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


def _push_page_op(s: Session, op: pages.PageOp) -> dict:
    try:
        pages.apply(s.layout, op)             # validate against the current layout
    except pages.PageError as ex:
        raise HTTPException(409, str(ex))
    s.ops.append(op)
    _save_draft(s)
    log.info("page %s doc %s: %d page(s) now", op.kind, s.id, len(s.layout))
    return {"edits": len(s.ops), "unsaved": s.unsaved, "layout": _layout_json(s)}


class PagesReq(BaseModel):
    doc: str
    positions: list[int]


class RotateReq(PagesReq):
    degrees: int = 90                      # clockwise; -90 turns left


class MoveReq(BaseModel):
    doc: str
    order: list[int]                       # current positions in their new order


class InsertReq(BaseModel):
    doc: str
    at: int                                # the new pages start here (len = at the end)
    path: str | None = None                # another PDF; None = one blank page
    ranges: str | None = None              # pages of that PDF, e.g. "1-3, 5"; None = all


@app.post("/pages/delete")
def pages_delete(req: PagesReq):
    with LOCK:
        s = _session(req.doc)
        ps = tuple(sorted(set(req.positions)))
        return _push_page_op(s, pages.PageOp("delete", positions=ps, label=f"删除 {len(ps)} 页"))


@app.post("/pages/rotate")
def pages_rotate(req: RotateReq):
    with LOCK:
        s = _session(req.doc)
        ps = tuple(sorted(set(req.positions)))
        way = {90: "向右转", 270: "向左转", 180: "转 180°"}.get(req.degrees % 360, f"转 {req.degrees}°")
        return _push_page_op(s, pages.PageOp("rotate", positions=ps, degrees=req.degrees % 360,
                                             label=f"{len(ps)} 页{way}"))


@app.post("/pages/move")
def pages_move(req: MoveReq):
    with LOCK:
        s = _session(req.doc)
        return _push_page_op(s, pages.PageOp("move", order=tuple(req.order), label="调整页序"))


@app.post("/pages/insert")
def pages_insert(req: InsertReq):
    with LOCK:
        s = _session(req.doc)
        lay = s.layout
        if req.path is None:
            # A blank page the size of its neighbour (as it is shown, rotation included).
            nb = lay[min(max(req.at - 1, 0), len(lay) - 1)]
            if nb.src == pages.BLANK:
                w, h = nb.size or (595.0, 842.0)
            else:
                r = (s.doc if nb.src == pages.ORIG else s.sources[nb.src].doc)[nb.page].rect
                w, h = r.width, r.height
            if nb.rotate % 180:
                w, h = h, w
            op = pages.PageOp("insert", at=req.at, slots=(pages.Slot(pages.BLANK, 0, size=(w, h)),),
                              label="插入空白页")
            return _push_page_op(s, op)
        path = Path(req.path).expanduser().resolve()
        if not path.is_file():
            raise HTTPException(404, f"找不到这个文件：{path}")
        try:
            raw = path.read_bytes()
        except OSError as ex:
            log.info("insert %s failed: %s", path, _where(ex))
            raise HTTPException(422, CANNOT_OPEN)
        sha = drafts.sha256(raw)
        sid = next((k for k, v in s.sources.items() if v.path == path and s.source_sha[k] == sha), None)
        if sid is None:
            try:
                d = fitz.open("pdf", raw)
            except Exception as ex:
                log.info("insert %s failed: %s", path, _where(ex))
                raise HTTPException(422, CANNOT_OPEN)
            if d.needs_pass or not d.is_pdf or d.page_count == 0:
                d.close()
                raise HTTPException(422, f"{path.name} 有密码或者不是 PDF，不能插入")
            sid = uuid.uuid4().hex[:8]
            s.sources[sid] = pages.Source(path, d)
            s.source_sha[sid] = sha
        n = s.sources[sid].pages
        try:
            rng = pages.parse_ranges(req.ranges, n) if req.ranges and req.ranges.strip() else [(0, n - 1)]
        except pages.PageError as ex:
            raise HTTPException(422, str(ex))
        slots = tuple(pages.Slot(sid, p) for a, b in rng for p in range(a, b + 1))
        return _push_page_op(s, pages.PageOp("insert", at=req.at, slots=slots,
                                             label=f"插入 {path.name} 的 {len(slots)} 页"))


class SplitReq(SaveReq):
    ranges: str                            # e.g. "1-3, 4-19"; "each" = one file per page


@app.post("/split")
def split(req: SplitReq):
    """Save everything (with all checks), then cut the saved file into parts next to it."""
    with LOCK:
        s = _session(req.doc)
        n = len(s.layout)
        try:
            rng = ([(i, i) for i in range(n)] if req.ranges.strip() in ("each", "每页") else
                   pages.parse_ranges(req.ranges, n))
        except pages.PageError as ex:
            raise HTTPException(422, str(ex))
        # Which parts may be replaced is decided before the replay, like the main
        # file: overwrite, or this session's own unchanged part. Any other part is
        # created only if absent, so one made meanwhile by another program is kept.
        out = _out_path(s, req.out_name)
        parts_ok = {p: _replace_ok(s, p, req.overwrite) for p in pages.part_paths(str(out), rng)
                    if engine.name_fits(p)}       # too long: _save answers 422 first
        # main file and parts are checked together: on a conflict nothing is written
        saved = _save(s, req.overwrite, req.out_name, ranges=rng)
        if not saved["ok"]:                 # the main file stays for inspection; no parts
            # Parts of an earlier split are left alone, but no longer match the main file.
            stale = pages.existing_parts(saved["path"])
            log.info("split doc %s refused: save not ok (%d earlier part(s) on disk)", s.id, len(stale))
            return _not_split(saved, "保存核对没通过" + (
                "；之前拆出的分卷还在，和这次写出的文件不一致：" + "、".join(Path(p).name for p in stale)
                if stale else ""), stale)
        try:
            parts = pages.split(saved["path"], rng, overwrite=lambda p: parts_ok.get(p, False))
        except pages.PartError as ex:       # checked before writing: no part landed
            log.info("split doc %s refused: %d part(s) with a wrong page count", s.id, len(ex.problems))
            return _not_split(saved, "；".join(ex.problems))
        except engine.OutputExists as ex:
            written = getattr(ex, "written", [])
            for p in written:
                _record_write(s, p)     # ours: a retry must not ask about them
            _save_draft(s)
            log.info("split doc %s: exists conflict %s (created or changed meanwhile)", s.id,
                     ", ".join(Path(p).name for p in ex.paths))
            # The main file (fully checked) and the parts before the conflict are on
            # disk: say so, so the page can show them if the user cancels.
            saved["parts"] = written
            raise HTTPException(409, detail={"exists": ex.paths, "suggestion": _suggest(s, rng, out),
                                             "saved": saved})
        for p in parts:
            _record_write(s, p)
        _save_draft(s)
        problems = _check_parts(parts, rng)
        log.info("split doc %s into %d file(s), parts ok=%s", s.id, len(parts), not problems)
        saved.update(parts=parts, stale_parts=[], unsaved=s.unsaved, split={
            "done": not problems,
            "reason": "分卷写出后核对不通过：" + "；".join(problems) if problems else ""})
        return saved


def _not_split(saved: dict, why: str, stale: list[str] = ()) -> dict:
    """The /split answer when no part was written. reason is the whole message the page shows."""
    saved.update(parts=[], stale_parts=list(stale), split={"done": False, "reason": f"没有拆分：{why}"})
    return saved


def _check_parts(parts: list[str], ranges: list[tuple[int, int]]) -> list[str]:
    """Each written part opens and has b - a + 1 pages (read back from disk)."""
    problems = []
    for p, (a, b) in zip(parts, ranges):
        try:
            with fitz.open(p) as d:
                got = d.page_count
        except Exception as ex:
            problems.append(f"{Path(p).name} 打不开：{ex}")
            continue
        if got != b - a + 1:
            problems.append(f"{Path(p).name} 有 {got} 页，应为 {b - a + 1} 页")
    return problems


class CloseReq(DocReq):
    only_saved: bool = False               # refuse while there are changes that are in no file


NOT_KEPT = "这次没有保存住：文件刚写好，就被别的程序换掉或删掉了。你的修改都还在，请再保存一次"


@app.post("/close")
def close(req: CloseReq):
    with LOCK:
        s = SESSIONS.get(req.doc)
        if s and getattr(req, "only_saved", False) and _unsaved(s):     # a plain DocReq closes too
            raise HTTPException(409, NOT_KEPT)
        if s:
            SESSIONS.pop(req.doc)
            _drop_draft(s)
            s.close()
        return {"closed": bool(s)}


def pick_pdf() -> str | None:
    """Native file dialog (the browser cannot hand us a full path). None if cancelled."""
    return pick_file('{"com.adobe.pdf"}', "选择要修改的 PDF")


def pick_file(types: str, prompt: str) -> str | None:
    if file_picker is not None:
        return file_picker(types, prompt)
    r = subprocess.run(["osascript", "-e", "activate",      # bring the dialog in front
                        "-e", f'POSIX path of (choose file of type {types} '
                              f'with prompt "{prompt}")'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        if "-128" in r.stderr:                             # user cancelled
            return None
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


@app.post("/pick", dependencies=[Depends(require_local_origin)])
def pick():
    try:                                                   # not under LOCK: waits for the user
        return {"path": pick_pdf()}
    except RuntimeError as ex:
        log.error("file dialog failed: %s", ex)
        raise HTTPException(500, "选文件的窗口没能打开，请再试一次")


@app.get("/health")
def health():
    idx = font_index()
    return {"version": __version__, "port": current_port,
            "fonts_missing": [label for label, name in FONT_CHECKLIST if not idx.find(name)]}


@app.post("/fonts/rescan", dependencies=[Depends(require_local_origin)])
def fonts_rescan():
    """The banner's 「重新检测」: pick up fonts installed while the app was running."""
    global _font_index
    with LOCK:
        _font_index = LocalFontIndex()
        for s in SESSIONS.values():
            s.reload_fonts()
    h = health()
    log.info("fonts rescan: %d missing", len(h["fonts_missing"]))
    return h


# Sec-Fetch-Site values a navigation from our own side has: typed in or opened by the
# menu-bar app (none), or the page itself (same-origin). A missing header passes too.
OWN_NAVIGATION = ("none", "same-origin")


@app.get("/")
def index(request: Request):
    """The page. What opens a file is ?open=<one-time token> (see issue_open_token); the page
    ignores ?path=. As a second line, a link from another site (cross-site, or same-site such
    as another port on 127.0.0.1) carrying either is sent to plain /."""
    fetch_site = request.headers.get("sec-fetch-site")
    if (("path" in request.query_params or "open" in request.query_params)
            and fetch_site is not None and fetch_site not in OWN_NAVIGATION):
        log.info("GET / with ?path= or ?open= from %s: redirected to /",
                 fetch_site if fetch_site in ("cross-site", "same-site") else "another Sec-Fetch-Site")
        return RedirectResponse("/", 303, headers={"Cache-Control": "no-store"})
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- main ----

def _open_browser_when_up(url: str, port: int = PORT) -> None:
    def wait():
        for _ in range(100):
            try:
                with socket.create_connection((HOST, port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        webbrowser.open(url)
    threading.Thread(target=wait, daemon=True).start()


def main(argv=None):
    import uvicorn
    ap = argparse.ArgumentParser(prog="python -m pdf_rewrite.server")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args(argv)
    if not logging.getLogger().handlers:      # the menu-bar app sets up its own log file
        logging.basicConfig(level=logging.INFO)
    if not a.no_browser:
        _open_browser_when_up(f"http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
