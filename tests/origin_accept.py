"""Origin acceptance: the local server only takes requests from its own page.
Starts server.app with uvicorn in a thread of this process on a free port and
sends real HTTP requests with urllib. server.pick_file is replaced by one that
returns None and server.LocalFontIndex by a light fake, so no dialog pops up and
no fonts are scanned; both (and server._font_index) are put back afterwards.

    python tests/origin_accept.py

Our Origins are http://127.0.0.1:P and http://localhost:P, P = the port the
server listens on; the Host header is not used for them, so the two names are
interchangeable (a page opened at one may send the other).

Checks (P = the port, self = http://127.0.0.1:P):
  /pick, /sig/pick, /fonts/rescan, each:
    1. no Origin -> 403
    2. Origin http://evil.example -> 403
    3. Origin null -> 403
    4. Origin http://localhost:P with Host 127.0.0.1:P -> 200 (both names are ours)
    5. Origin self -> 200 ({"path": null} / {"sig": null} / the health answer)
    6. Origin http://localhost:P with Host localhost:P -> 200 (the page opened at localhost)
    6b. Origin http://127.0.0.1:<another port> -> 403
  /open:
    7. no Origin -> passes the check (404 no such file)
    8. a foreign Origin -> 403
    9. Sec-Fetch-Site: cross-site -> 403
  10. GET /health with a foreign Origin -> 200
  Host checks (TrustedHostMiddleware), on POST /open:
    11. forged Host evil.example:P with our Origin -> 400
    12. forged Host evil.example:P with the Origin matching it -> 403 (refused by
        the Origin check, which runs first; refused either way)
    13. IPv6 Host [::1]:P with our Origin -> 400 (only 127.0.0.1 / localhost are
        allowed; the server listens on 127.0.0.1 only, so ::1 cannot reach it anyway)
    14. IPv6 Host [::1]:P with Origin http://[::1]:P -> 403
  GET /?path=<file> (the page ignores it; this redirect is a second line), redirects
  not followed:
    15. Sec-Fetch-Site: cross-site -> 303 to / (a link on another web site)
    16. Sec-Fetch-Site: same-site -> 303 to / (e.g. a page on another port of 127.0.0.1)
    17. Sec-Fetch-Site: none -> 200 page (typed in, or a link opened from another app)
    18. Sec-Fetch-Site: same-origin -> 200 page
    19. no Sec-Fetch-Site -> 200 page (scripts, browsers without fetch metadata)
    20. GET / without ?path= and Sec-Fetch-Site: cross-site -> 200 page
    20b. GET /?open=<token> with Sec-Fetch-Site: cross-site -> 303 to /
  21. X-Frame-Options: DENY and Content-Security-Policy: frame-ancestors 'none' on
      the page, the redirect of 15, GET /health, a 403, TrustedHost's 400, and a 500
      from an uncaught error (GET /health with font_index made to raise), whose
      answer must not carry the error text
  One-time open tokens (server.issue_open_token, what the menu bar's 「打开 PDF…」 uses):
    22. POST /open {token} -> 200 with that file's path
    23. the same token again -> 410
    24. an unknown token -> 410
    25. an expired token (OPEN_TOKEN_TTL made negative) -> 410, and it stays refused
    26. POST /open with neither path nor token -> 422
    27. one token sent by 8 threads at once, 20 rounds -> exactly one 200 per round,
        the rest 410. The token store is swapped for a dict whose reads pause 5 ms,
        so a check-then-act without the lock loses every round, not now and then
    28. 2000 tokens: all different, each >= 32 URL-safe characters (>= 192 bits)
    29. while 22-28 and 30 run, every log record (pdf_rewrite and uvicorn loggers at
        DEBUG) is collected: none contains any 8-character piece of any token, as written
        or percent-decoded any number of times and fullwidth-folded (readings()), and the
        refusals were logged at all
    30. uvicorn's access log for GET /?…<live token> is exactly one record, without
        control characters, with every open= parameter hidden and no 8-character piece of
        the token, for: ?open=<t>, ?case=x&open=<t> (not the first parameter), ?%6Fpen=<t>
        (encoded key), ?%6f%70%65%6e=<t> (all of the key, lower-case hex), ?open=<t, first
        character percent-encoded>, ?case=x;open=<t> (";" separates nothing for the server
        or the page, but the token must not reach the log either), %0A / %0D / %1B in
        another parameter (g: no forged line, no escape sequence), ?open=x&open=<t> (h),
        %26 / %20 inside the token (i, j); names the server does not read as open (the
        token stays live): OPEN, Open, oPeN, %4Fpen, %256Fpen, +open, %20open, open%20,
        open+, open=x&OPEN=<t>, %09open, open%00, %0Aopen, fullwidth ｏｐｅｎ, open%3D<t>,
        %2525256Fpen (k-z1); and the token outside any open= parameter: x=<t>, x=<t encoded
        twice>, /<t> in the path, x=<t fullwidth>, /<t encoded twice> in the path (z2-z6).
        Everything but the exactly-spelled open= is hidden by rule 2 (live-token pieces).
    30zz. no access log line has a control character
    32a-b. request targets that do not start with "/", sent over a raw socket: the
        absolute form http://127.0.0.1:P/?open=<t> and *?open=<t> -> token hidden
    33a. after POST /open {token} the token and its pieces are gone from the mask's list
    33b. POST /open?open=<t> with body {token: t}: the access line of that request, written
        after the token was used and forgotten, still hides it (rule 1, exact open=)
    33c-d. the one known leak: POST /open?x=<t> / ?OPEN=<t> with body {token: t} logs t,
        because it was used (and forgotten) before the line was written and the name is
        not exactly open; t is already dead there (POST /open {token: t} -> 410). These
        two tokens are left out of step 29 on purpose.
    31. issue_open_token (its loop dropping expired tokens) and token use run at the same
        time from 4 threads each over a store of 100000 live and 1000 expired tokens (switch interval made
        tiny, so threads change often) -> no error in either; no token used twice
Exit 1 on any failure.

run() does the same from Python and returns (name, ok, detail) per step
(tests/test_regress.py calls it).

tests/path_param_browser.py checks the page in a real Chromium: only a token opens
a file; ?path= never does, however the browser got there.
"""
import contextlib
import json
import logging
import re
import socket
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock
from urllib.parse import unquote_plus

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402
import uvicorn  # noqa: E402

from pdf_rewrite import server  # noqa: E402

results = []          # (name, ok, detail) of the run in progress
_echo = True


def step(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    if _echo:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


class FakeFontIndex:
    """Stands in for LocalFontIndex: every font is "found", nothing is scanned."""
    def find(self, name):
        return name


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def serve():
    """server.app on a free port in a thread, with the dialog and font scan faked.
    Yields the port; the fakes do not outlive the block."""
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning"))
    with mock.patch.object(server, "pick_file", lambda *a, **k: None), \
         mock.patch.object(server, "LocalFontIndex", FakeFontIndex), \
         mock.patch.object(server, "_font_index", None):
        t = threading.Thread(target=srv.run, daemon=True)
        t.start()
        try:
            for _ in range(200):
                if srv.started:
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("server did not start")
            yield port
        finally:
            srv.should_exit = True
            t.join(10)


def call(port, method, path, headers=(), body=None):
    """(status, parsed body) of one request to 127.0.0.1:port."""
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in dict(headers).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as ex:
        raw = ex.read()
        try:
            return ex.code, json.loads(raw)
        except ValueError:
            return ex.code, raw.decode(errors="replace")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def get_page(port, path, headers=()):
    """(status, Location, body) of a GET to 127.0.0.1:port, redirects not followed."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=dict(headers))
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as r:
            return r.status, r.headers.get("Location"), r.read()
    except urllib.error.HTTPError as ex:
        return ex.code, ex.headers.get("Location"), ex.read()


def path_param(port):
    """Steps 15-20b: only our own navigations may carry ?path= or ?open= to the page."""
    q = "/?path=%2Ftmp%2Forigin_accept.pdf"
    for n, name, path, site, page in (
            (15, "?path= cross-site", q, "cross-site", False),
            (16, "?path= same-site", q, "same-site", False),
            (17, "?path= none", q, "none", True),
            (18, "?path= same-origin", q, "same-origin", True),
            (19, "?path= no Sec-Fetch-Site", q, None, True),
            (20, "plain / cross-site", "/", "cross-site", True),
            ("20b", "?open= cross-site", "/?open=abc", "cross-site", False)):
        st, loc, body = get_page(port, path, {"Sec-Fetch-Site": site} if site else {})
        ok = (st == 200 and b"<html" in body) if page else (st == 303 and loc == "/")
        step(f"{n} GET {name} -> {'200 page' if page else '303 to /'}", ok, f"{st} {loc}")


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))       # message, args and any traceback


@contextlib.contextmanager
def collect_logs():
    """Every log record of the server (pdf_rewrite, uvicorn) at DEBUG, as formatted lines."""
    h = _Collect()
    # On each logger, not only the root: uvicorn's own config stops propagation.
    loggers = [logging.getLogger(n) for n in ("", "pdf_rewrite", "uvicorn", "uvicorn.error", "uvicorn.access")]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
    try:
        yield h.lines                 # a record that propagates is in here more than once; harmless
    finally:
        for lg, lv in zip(loggers, levels):
            lg.removeHandler(h)
            lg.setLevel(lv)


def open_tokens(port):
    """Steps 22-29: a token opens its file once, within OPEN_TOKEN_TTL; tokens cannot be guessed
    and never reach the log."""
    issued = []
    real_issue = server.issue_open_token

    def issue(path):
        issued.append(real_issue(path))
        return issued[-1]
    with collect_logs() as lines, mock.patch.object(server, "issue_open_token", issue):
        _open_tokens(port, issue)
        access_log(port, issue, lines)
        other_targets(port, issue, lines)
        used_token(port, issue, real_issue, lines)
    bits = set().union(*(pieces(t) for t in issued))
    leaked = [ln for ln in lines if any(text[i:i + 8] in bits for text in readings(ln)
                                         for i in range(len(text) - 7))]
    refused = [ln for ln in lines if "open token refused" in ln]
    step("29 no 8-character piece of any token in any log record", not leaked and refused,
         f"{len(lines)} records, {len(refused)} refusals, {len(issued)} tokens, leaked: {leaked[:2]}")
    issue_and_use()


CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def readings(line):
    """line as written, and as a reader might decode it: percent-decoded once, twice, ...
    until it stops changing, and that with fullwidth letters folded (NFKC)."""
    out = [line]
    for _ in range(32):
        once = unquote_plus(out[-1])
        if once == out[-1]:
            break
        out.append(once)
    out.append(unicodedata.normalize("NFKC", out[-1]))
    return out


def pieces(token, n=8):
    """Every n-character piece of token."""
    return {token[i:i + n] for i in range(len(token) - n + 1)}


FULLWIDTH_OPEN = "%EF%BD%8F%EF%BD%90%EF%BD%85%EF%BD%8E"     # ｏｐｅｎ in UTF-8


def _fullwidth(text):
    """text in fullwidth letters, percent-encoded as UTF-8."""
    return "".join(f"%{b:02X}" for c in text for b in (chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c).encode())


def _enc_all(text):
    return "".join(f"%{ord(c):02X}" for c in text)


# (case, label, URL for token t). The case=<case> parameter finds the line; it is kept.
ACCESS_CASES = [
    ("a", "open=<t>", lambda t: f"/?open={t}&case=a"),
    ("b", "&open=<t>, not first", lambda t: f"/?case=b&open={t}"),
    ("c", "%6Fpen=<t>", lambda t: f"/?case=c&%6Fpen={t}"),
    ("d", "%6f%70%65%6e=<t>", lambda t: f"/?case=d&%6f%70%65%6e={t}"),
    ("e", "open=%XX<rest of t>", lambda t: f"/?case=e&open=%{ord(t[0]):02X}{t[1:]}"),
    ("f", ";open=<t>", lambda t: f"/?case=f;open={t}"),
    ("g", "%0A / %0D / %1B in another parameter: no new line, no control character",
     lambda t: f"/?case=g&x=%0A127.0.0.1:1%20-%20%22FORGED%20line%22%1B%5B31m%0D&open={t}"),
    ("h", "open=x&open=<t>: every open= blanked", lambda t: f"/?case=h&open=x&open={t}"),
    ("i", "open=<4 of t>%26<rest>", lambda t: f"/?case=i&open={t[:4]}%26{t[4:]}"),
    ("j", "open=<4 of t>%20<rest>", lambda t: f"/?case=j&open={t[:4]}%20{t[4:]}"),
    # names the server and the page do not read as open, so the token stays valid
    ("k", "OPEN=<t>", lambda t: f"/?case=k&OPEN={t}"),
    ("l", "Open=<t>", lambda t: f"/?case=l&Open={t}"),
    ("m", "oPeN=<t>", lambda t: f"/?case=m&oPeN={t}"),
    ("n", "%4Fpen=<t>", lambda t: f"/?case=n&%4Fpen={t}"),
    ("o", "%256Fpen=<t> (encoded twice)", lambda t: f"/?case=o&%256Fpen={t}"),
    ("p", "+open=<t>", lambda t: f"/?case=p&+open={t}"),
    ("q", "%20open=<t>", lambda t: f"/?case=q&%20open={t}"),
    ("r", "open%20=<t>", lambda t: f"/?case=r&open%20={t}"),
    ("s", "open+=<t>", lambda t: f"/?case=s&open+={t}"),
    ("t", "open=x&OPEN=<t>", lambda t: f"/?case=t&open=x&OPEN={t}"),
    ("u", "%09open=<t> (tab)", lambda t: f"/?case=u&%09open={t}"),
    ("v", "open%00=<t> (null)", lambda t: f"/?case=v&open%00={t}"),
    ("w", "%0Aopen=<t>", lambda t: f"/?case=w&%0Aopen={t}"),
    ("x", "fullwidth ｏｐｅｎ=<t>", lambda t: f"/?case=x&{FULLWIDTH_OPEN}={t}"),
    ("y", "open%3D<t> (= encoded)", lambda t: f"/?case=y&open%3D{t}"),
    ("z1", "%2525256Fpen=<t> (encoded 4 times)", lambda t: f"/?case=z1&%2525256Fpen={t}"),
    # the token outside any open= parameter: masked by its value
    ("z2", "x=<t>", lambda t: f"/?case=z2&x={t}"),
    ("z3", "x=<t, every character encoded twice>",
     lambda t: f"/?case=z3&x={_enc_all(t).replace('%', '%25')}"),
    ("z4", "/<t> in the path (404)", lambda t: f"/{t}?case=z4"),
    ("z6", "/<t, every character encoded twice> in the path (404)",
     lambda t: f"/{_enc_all(t).replace('%', '%25')}?case=z6"),
    ("z5", "x=<t, fullwidth>", lambda t: "/?case=z5&x=" + _fullwidth(t)),
]


def access_log(port, issue, lines):
    """Step 30: the access log line of a URL carrying a token, in many spellings. Each must be
    one log record, without control characters, with every open= parameter written as "open=…"
    and no 8-character piece of the token, also after percent-decoding the line."""
    for case, label, url in ACCESS_CASES:
        tok = issue("/nonexistent.pdf")
        n = len(lines)
        st, _, _ = get_page(port, url(tok))
        time.sleep(0.2)                                   # the access line is written after the answer
        new = lines[n:]
        mine = [ln for ln in new if re.search(rf'"GET /\S*[?&;]case={case}[&; ]', ln)]
        bits = pieces(tok)
        bad = [ln for ln in mine if any(b in text for text in readings(ln) for b in bits)]
        ctrl = [ln for ln in new if CONTROL.search(ln)]
        opens = [seg for ln in mine for seg in re.split(r"[?&; ]", ln) if unquote_plus(seg).startswith("open=")]
        unmasked = [seg for seg in opens if seg != "open=…"]
        ok = st in (200, 404) and len(mine) == 1 and len(new) == 1 and not bad and not ctrl and not unmasked
        step(f"30{case} access log: {label}", ok, f"{st} records={len(new)} {[repr(ln) for ln in new[:2]]}")
    with_control = [ln for ln in lines if '"GET /' in ln and CONTROL.search(ln)]
    step("30zz no access log line has a control character", not with_control, repr(with_control[:1]))


def raw_get(port, target):
    """Send GET <target> over a plain socket (urllib cannot send these forms); the status line."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sk:
        sk.sendall(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
        data = b""
        while chunk := sk.recv(65536):
            data += chunk
    return data.split(b"\r\n", 1)[0].decode(errors="replace")


def other_targets(port, issue, lines):
    """Steps 32a-b: request targets that do not start with "/" still get the mask."""
    for n, label, target in (("32a", "absolute-form GET http://127.0.0.1:P/?open=<t>",
                              lambda t: f"http://127.0.0.1:{port}/?open={t}"),
                             ("32b", "GET *?open=<t>", lambda t: f"*?open={t}")):
        tok = issue("/nonexistent.pdf")
        k = len(lines)
        status = raw_get(port, target(tok))
        time.sleep(0.2)
        new = lines[k:]
        access = [ln for ln in new if '"GET ' in ln]
        bad = [ln for ln in new if any(b in text for text in readings(ln) for b in pieces(tok))]
        step(f"{n} access log: {label}", access and not bad and not any(CONTROL.search(ln) for ln in new),
             f"{status!r} {[repr(ln) for ln in new[:2]]}")


def used_token(port, issue, issue_untracked, lines):
    """Steps 33a-d: a used token is forgotten at once by the log mask; the access line of the
    request that used it hides open=<t> (rule 1), and logs it under any other name (33c-d, the
    one known leak, of a token that no longer opens anything)."""
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp, "used.pdf")
        doc = pymupdf.open()
        doc.new_page()
        doc.save(pdf)

        def use(query, tok):
            k = len(lines)
            st, b = call(port, "POST", f"/open?{query}", body={"token": tok})
            time.sleep(0.2)
            if st == 200:
                call(port, "POST", "/close", body={"doc": b["doc_id"]})
            return st, [ln for ln in lines[k:] if "POST /open?" in ln]

        tok = issue(str(pdf))
        st, _ = use("case=33a", tok)
        with server._open_tokens_lock:
            kept = tok in server._issued_tokens, sorted(p for p in pieces(tok) if p in server._token_pieces)
        step("33a a used token is dropped from the log mask's list at once", st == 200 and kept == (False, []),
             f"{st} still listed={kept[0]}, pieces left={len(kept[1])}")

        tok = issue(str(pdf))
        st, mine = use(f"case=33b&open={tok}", tok)
        bad = [ln for ln in mine if any(p in text for text in readings(ln) for p in pieces(tok))]
        step("33b POST /open?open=<t> using that token: its access line hides it (rule 1)",
             st == 200 and mine and not bad, f"{st} {mine[:1]}")

        for n, name in (("33c", "x"), ("33d", "OPEN")):
            tok = issue_untracked(str(pdf))          # expected in the log: kept out of step 29
            st, mine = use(f"case={n}&{name}={tok}", tok)
            shown = [ln for ln in mine if tok in ln]
            again, _ = call(port, "POST", "/open", body={"token": tok})
            step(f"{n} known leak: POST /open?{name}=<t> using t logs t, which is already dead (410)",
                 st == 200 and shown and again == 410, f"{st} then {again} {mine[:1]}")


def issue_and_use():
    """Step 31: issuing (which drops expired tokens) and using tokens at the same time."""
    now = time.monotonic()
    store = {f"filler-{i}": ("/nonexistent.pdf", now + 3600) for i in range(100000)}   # long to loop over
    store.update({f"expired-{i}": ("/nonexistent.pdf", now - 1) for i in range(1000)})  # for the sweep to drop
    errors, used, issued = [], [], []
    issued_lock = threading.Lock()
    stop = threading.Event()

    def issuer():
        try:
            for _ in range(60):
                t = server.issue_open_token("/nonexistent.pdf")
                with issued_lock:
                    issued.append(t)
        except Exception as ex:
            errors.append(f"issue: {type(ex).__name__}: {ex}")

    def user():
        try:
            while not stop.is_set():
                with issued_lock:
                    t = issued.pop() if issued else None
                if t is None:
                    time.sleep(0)
                    continue
                if server._take_open_token(t) is not None:
                    used.append(t)
        except Exception as ex:
            errors.append(f"use: {type(ex).__name__}: {ex}")

    switch = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    with mock.patch.object(server, "_open_tokens", store):
        try:
            issuers = [threading.Thread(target=issuer) for _ in range(4)]
            users = [threading.Thread(target=user) for _ in range(4)]
            for t in issuers + users:
                t.start()
            for t in issuers:
                t.join(120)
            stop.set()
            for t in users:
                t.join(30)
        finally:
            sys.setswitchinterval(switch)
    step("31 issuing and using tokens at the same time: no error, each used once",
         not errors and used and len(used) == len(set(used)),
         f"{len(errors)} errors {errors[:2]}, {len(used)} used, {len(set(used))} different")


class _SlowDict(dict):
    """Reads pause, so threads that check and then act on the token store interleave."""
    def get(self, *a):
        time.sleep(0.005)
        return super().get(*a)

    def pop(self, *a):
        time.sleep(0.005)
        return super().pop(*a)

    def __getitem__(self, k):
        time.sleep(0.005)
        return super().__getitem__(k)

    def __contains__(self, k):
        time.sleep(0.005)
        return super().__contains__(k)


def _open_tokens(port, issue):
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp, "token.pdf")
        doc = pymupdf.open()
        doc.new_page()
        doc.save(pdf)
        tok = issue(str(pdf))
        st, b = call(port, "POST", "/open", body={"token": tok})
        ok = st == 200 and b.get("path") == str(pdf.resolve())
        step("22 /open with a token -> 200, its file", ok, f"{st} {b.get('path') if isinstance(b, dict) else b}")
        if ok:
            call(port, "POST", "/close", body={"doc": b["doc_id"]})
        st, b = call(port, "POST", "/open", body={"token": tok})
        step("23 the same token again -> 410", st == 410, f"{st} {b}")
        st, b = call(port, "POST", "/open", body={"token": "not-a-token"})
        step("24 an unknown token -> 410", st == 410, f"{st} {b}")
        with mock.patch.object(server, "OPEN_TOKEN_TTL", -1):
            old = issue(str(pdf))
        st, b = call(port, "POST", "/open", body={"token": old})
        st2, _ = call(port, "POST", "/open", body={"token": old})
        step("25 an expired token -> 410", st == 410 and st2 == 410, f"{st} {st2} {b}")
        st, b = call(port, "POST", "/open", body={})
        step("26 /open with neither path nor token -> 422", st == 422, f"{st} {b}")

        rounds, threads, bad = 20, 8, []
        real = server._open_tokens
        try:
            for r in range(rounds):
                tok = issue(str(pdf))
                gate = threading.Barrier(threads)
                got = []

                def use():
                    gate.wait()
                    got.append(call(port, "POST", "/open", body={"token": tok})[0])
                ts = [threading.Thread(target=use) for _ in range(threads)]
                slow = _SlowDict({tok: real.pop(tok)})       # just this round's token
                with mock.patch.object(server, "_open_tokens", slow):
                    for t in ts:
                        t.start()
                    for t in ts:
                        t.join(30)
                if sorted(got) != [200] + [410] * (threads - 1):
                    bad.append((r, sorted(got)))
        finally:
            for doc_id in [i for i, x in server.SESSIONS.items() if x.path == pdf.resolve()]:
                call(port, "POST", "/close", body={"doc": doc_id})
        step(f"27 one token from {threads} threads at once, {rounds} rounds -> exactly one 200 each",
             not bad, f"bad rounds: {bad[:3]}")

        many = [issue(str(pdf)) for _ in range(2000)]
        with server._open_tokens_lock:
            for t in many:
                server._open_tokens.pop(t, None)
        short = [t for t in many if len(t) < 32 or not re.fullmatch(r"[A-Za-z0-9_-]+", t)]
        step("28 2000 tokens: all different, >= 32 URL-safe characters",
             len(set(many)) == len(many) and not short,
             f"{len(set(many))} different, too short / odd: {short[:3]}")


def get_headers(port, method, path, headers=()):
    """(status, headers, body) of one request, redirects not followed."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=dict(headers), method=method,
                                 data=b"" if method == "POST" else None)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as ex:
        return ex.code, ex.headers, ex.read()


def no_framing(port):
    """Step 21: no response of ours may be shown in another page's frame."""
    for name, method, path, headers in (
            ("page", "GET", "/", {}),
            ("?path= redirect", "GET", "/?path=%2Fx.pdf", {"Sec-Fetch-Site": "cross-site"}),
            ("/health", "GET", "/health", {}),
            ("403", "POST", "/pick", {}),
            ("400 bad Host", "GET", "/", {"Host": f"evil.example:{port}"})):
        st, h, _ = get_headers(port, method, path, headers)
        ok = h.get("X-Frame-Options") == "DENY" and h.get("Content-Security-Policy") == "frame-ancestors 'none'"
        step(f"21 no framing: {name}", ok, f"{st} {h.get('X-Frame-Options')} | {h.get('Content-Security-Policy')}")
    secret = "origin_accept internal detail"

    def boom():
        raise RuntimeError(secret)
    with mock.patch.object(server, "font_index", boom), \
         mock.patch.object(logging.getLogger("uvicorn.error"), "disabled", True):   # expected traceback
        st, h, body = get_headers(port, "GET", "/health")
        time.sleep(0.5)               # uvicorn logs the error after the answer is sent
    ok = (st == 500 and h.get("X-Frame-Options") == "DENY"
          and h.get("Content-Security-Policy") == "frame-ancestors 'none'" and secret.encode() not in body)
    step("21 no framing: 500 from an uncaught error, no details", ok,
         f"{st} {h.get('X-Frame-Options')} | {h.get('Content-Security-Policy')} | {body[:80]!r}")


def dialog_routes(port):
    """Steps 1-6 for the three routes that need the page's own Origin."""
    own = f"http://127.0.0.1:{port}"
    local = f"http://localhost:{port}"
    expect = {"/pick": lambda b: b == {"path": None},
              "/sig/pick": lambda b: b == {"sig": None},
              "/fonts/rescan": lambda b: isinstance(b, dict) and b.get("fonts_missing") == []}
    for path, good in expect.items():
        for n, name, headers in (
                (1, "no Origin", {}),
                (2, "Origin http://evil.example", {"Origin": "http://evil.example"}),
                (3, "Origin null", {"Origin": "null"}),
                ("6b", "Origin of another port", {"Origin": f"http://127.0.0.1:{port + 1}"})):
            st, b = call(port, "POST", path, headers)
            step(f"{n} {path} {name} -> 403", st == 403, f"{st} {b}")
        st, b = call(port, "POST", path, {"Origin": local})
        step(f"4 {path} Origin localhost, Host 127.0.0.1 -> 200", st == 200 and good(b), f"{st} {b}")
        st, b = call(port, "POST", path, {"Origin": own})
        step(f"5 {path} own Origin -> 200", st == 200 and good(b), f"{st} {b}")
        st, b = call(port, "POST", path, {"Origin": local, "Host": f"localhost:{port}"})
        step(f"6 {path} opened at localhost -> 200", st == 200 and good(b), f"{st} {b}")


def other_routes(port):
    """Steps 7-10: other writes only refuse a foreign page; GET is not checked."""
    missing = {"path": "/nonexistent/origin_accept.pdf"}
    st, b = call(port, "POST", "/open", body=missing)
    step("7 /open without Origin passes the check (404)", st == 404, f"{st} {b}")
    st, b = call(port, "POST", "/open", {"Origin": "http://evil.example"}, missing)
    step("8 /open foreign Origin -> 403", st == 403, f"{st} {b}")
    st, b = call(port, "POST", "/open", {"Sec-Fetch-Site": "cross-site"}, missing)
    step("9 /open Sec-Fetch-Site cross-site -> 403", st == 403, f"{st} {b}")
    st, b = call(port, "GET", "/health", {"Origin": "http://evil.example"})
    step("10 GET /health foreign Origin -> 200", st == 200 and "version" in b, f"{st} {b}")


def host_checks(port):
    """Steps 11-14: a Host other than 127.0.0.1 / localhost never gets through."""
    missing = {"path": "/nonexistent/origin_accept.pdf"}
    own = f"http://127.0.0.1:{port}"
    for n, name, headers, want in (
            (11, "forged Host, our Origin", {"Host": f"evil.example:{port}", "Origin": own}, 400),
            (12, "forged Host, Origin matching it",
             {"Host": f"evil.example:{port}", "Origin": f"http://evil.example:{port}"}, 403),
            (13, "IPv6 Host, our Origin", {"Host": f"[::1]:{port}", "Origin": own}, 400),
            (14, "IPv6 Host, Origin matching it", {"Host": f"[::1]:{port}", "Origin": f"http://[::1]:{port}"}, 403)):
        st, b = call(port, "POST", "/open", headers, missing)
        step(f"{n} /open {name} -> {want}", st == want, f"{st} {b}")


def run(echo: bool = False) -> list[tuple[str, bool, str]]:
    """Every check above: (name, ok, detail) per step. No PDF needed: the checks
    test the request filter, not the routes behind it."""
    global results, _echo
    results, _echo = [], echo
    with serve() as port:
        dialog_routes(port)
        other_routes(port)
        host_checks(port)
        path_param(port)
        no_framing(port)
        open_tokens(port)
    return results


def main():
    res = run(echo=True)
    print(f"{sum(ok for _, ok, _ in res)}/{len(res)} passed")
    sys.exit(0 if all(ok for _, ok, _ in res) else 1)


if __name__ == "__main__":
    main()
