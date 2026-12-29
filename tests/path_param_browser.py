"""Which links may open a file, in a real browser. Only the app itself can: its window
loads /?open=<one-time token>; ?path= is ignored, however the browser got there. The page
keeps no file path in the browser; plain / shows the file the server has open, if any.
Needs Playwright (not in requirements):
    pip install playwright && playwright install chromium

    python tests/path_param_browser.py [--channel chrome]

Runs server.app in this process (origin_accept.serve: no dialogs, no font scan)
and a second little HTTP server standing in for another web site, then:
  1. /?open=<token from server.issue_open_token> (what the window loads): the page
     opens the file, keeps no path in the browser, and drops ?open= from the address
  2. plain / after that: the file still open on the server is shown again
  3a. a fresh token, in a fresh browser: opens its file (/open answers 200)
  3. the same token again, in a fresh browser: refused, nothing opened or
     remembered, the page says it has expired
  3b. a bad token while a path is stored under the key older versions kept the last
     file in: refused, that file is not opened instead, the key is removed
  4. /?path=<file> typed in (Sec-Fetch-Site: none): nothing opened or remembered
  5. another site's /redirect, opened as an external link (browser-initiated, as
     from mail or Slack), 302 to /?path=<file>: arrives with Sec-Fetch-Site: none
     and is still not opened or remembered
  6. a link on http://localhost:Q (cross-site to 127.0.0.1:P) to ?path=: redirected
     to /, nothing opened, nothing remembered
  7. a link on http://127.0.0.1:Q (same-site, another port): same as 6
  8. a cross-site link while the user's own file is open: the page shows the user's
     file, not the linked one
  9. a path under the keys of older versions ("pdfrewrite.lastFile", ".path",
     ".lastPath"; a link could plant the last two): not opened, all removed, and the
     page has no path box
 10. the page is served with X-Frame-Options: DENY and
     Content-Security-Policy: frame-ancestors 'none'
 11. with a file open, another web site shows the page in an iframe: the
     browser refuses to load it and no POST /open is sent
Each case starts from a fresh browser profile and with no file open on the server, unless noted. A case that times
out or raises counts as FAIL; the rest still run. Writes small PDFs to a
temporary directory only. Exit 1 on any failure.
"""
import argparse
import http.server
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pymupdf  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

import origin_accept  # noqa: E402
from origin_accept import free_port, serve, step  # noqa: E402

KEY = "pdfrewrite.lastFile"
OLD_KEYS = ("pdfrewrite.path", "pdfrewrite.lastPath")
TIMEOUT = 10000          # ms, for every navigation and wait


def make_pdf(path: Path):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "path param test", fontsize=12)
    doc.save(path)


def foreign_site(body: str = "", redirect: str | None = None):
    """An HTTP server on a free port serving body as its page, and /redirect as a 302
    to redirect. Returns (port, server)."""
    page = f"<!doctype html>{body}".encode()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect" and redirect:
                self.send_response(302)
                self.send_header("Location", redirect)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *a):
            pass

    port = free_port()
    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return port, srv


def opened(page, name: str) -> bool:
    try:
        page.wait_for_function(f"document.getElementById('docinfo').textContent.startsWith({name!r})",
                               timeout=TIMEOUT)
        return True
    except Exception:
        return False


def state(page):
    return page.url, page.evaluate(f"localStorage.getItem({KEY!r})"), page.inner_text("#docinfo")


def forget():
    """Close every file open on the server."""
    for s in list(origin_accept.server.SESSIONS.values()):
        s.close()
    origin_accept.server.SESSIONS.clear()


def no_session(path: Path) -> bool:
    return not any(str(s.path) == str(path) for s in origin_accept.server.SESSIONS.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default=None)
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp).resolve()          # /var -> /private/var on macOS: the app keeps resolved paths
        mine, theirs, planted = Path(tmp, "mine.pdf"), Path(tmp, "theirs.pdf"), Path(tmp, "planted.pdf")
        for p in (mine, theirs, planted):
            make_pdf(p)
        with serve() as port, sync_playwright() as pw:
            app = f"http://127.0.0.1:{port}"
            browser = pw.chromium.launch(channel=a.channel)

            def case(name, fn):
                """Run one case in a fresh browser profile; a timeout or error is a FAIL."""
                forget()
                ctx = browser.new_context()
                ctx.set_default_timeout(TIMEOUT)
                try:
                    ok, detail = fn(ctx)
                    step(name, ok, detail)
                except Exception as ex:
                    step(name, False, f"{type(ex).__name__}: {str(ex).splitlines()[0] if str(ex) else ''}")
                finally:
                    ctx.close()

            def settled(page):
                """Wait until the page has done whatever it does on start."""
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(500)

            def nothing_opened(page, path):
                url, kept, info = state(page)
                return (url == f"{app}/" and kept is None and info == ""
                        and page.is_visible("#home") and not origin_accept.server.SESSIONS,
                        f"{url} kept={kept} {info!r}")

            def link_from(host, ctx, target):
                """Click a link to target on a page at http://<host>:Q; returns our page."""
                q, srv = foreign_site(f'<a id="go" href="{target}">open</a>')
                try:
                    page = ctx.new_page()
                    redirects = []
                    page.on("response", lambda r: r.status == 303 and redirects.append(r.url))
                    page.goto(f"http://{host}:{q}/")
                    with page.expect_navigation(url=f"{app}/"):
                        page.click("#go")
                    settled(page)
                    return page, redirects
                finally:
                    srv.shutdown()

            def open_mine(ctx):
                page = ctx.new_page()
                page.goto(f"{app}/?open={origin_accept.server.issue_open_token(str(mine))}")
                return page, opened(page, mine.name)

            def menu_bar(ctx):                 # 1-2 share one profile
                page, ok = open_mine(ctx)
                url, kept, info = state(page)
                step("1 /?open=<token>: file opened, no path kept in the browser, ?open= dropped",
                     ok and kept is None and url == f"{app}/", f"{url} {kept} {info!r}")
                page.goto(f"{app}/")
                return opened(page, mine.name), state(page)[2]
            case("2 plain / shows the file that is still open", menu_bar)

            token = origin_accept.server.issue_open_token(str(theirs))
            first = {}

            def token_once(ctx):
                page = ctx.new_page()
                answers = []
                page.on("response", lambda r: r.url == f"{app}/open" and answers.append(r.status))
                page.goto(f"{app}/?open={token}")
                first["ok"] = opened(page, theirs.name) and answers == [200]
                url, kept, info = state(page)
                return first["ok"] and kept is None, f"/open answers={answers} kept={kept} {info!r}"
            case("3a a fresh token opens its file once", token_once)

            def reused(ctx):
                page = ctx.new_page()
                answers = []
                page.on("response", lambda r: r.url == f"{app}/open" and answers.append(r.status))
                page.goto(f"{app}/?open={token}")
                settled(page)
                url, kept, info = state(page)
                msg = page.inner_text("#homeMsg")
                return (first.get("ok") and answers == [410] and kept is None and info == ""
                        and not origin_accept.server.SESSIONS and "失效" in msg), \
                    f"first use opened={first.get('ok')} /open answers={answers} kept={kept} {info!r} msg={msg!r}"
            case("3 the same token again: refused, nothing opened or remembered", reused)

            def expired_and_old_key(ctx):
                page = ctx.new_page()
                page.goto(f"{app}/")
                page.evaluate(f"localStorage.setItem({KEY!r}, {str(planted)!r})")
                answers = []
                page.on("response", lambda r: r.url == f"{app}/open" and answers.append(r.status))
                page.goto(f"{app}/?open=no-such-token")
                settled(page)
                msg = page.inner_text("#homeMsg")
                ok, detail = nothing_opened(page, planted)
                return ok and answers == [410] and "失效" in msg, f"/open answers={answers} msg={msg!r} {detail}"
            case("3b bad token, a path under the old key: refused, that file not opened, key removed",
                 expired_and_old_key)

            def typed_path(ctx):
                page = ctx.new_page()
                page.goto(f"{app}/?path={quote(str(planted))}")
                settled(page)
                return nothing_opened(page, planted)
            case("4 /?path= typed in (Sec-Fetch-Site none): not opened, not remembered", typed_path)

            def external_redirect(ctx):
                q, srv = foreign_site(redirect=f"{app}/?path={quote(str(planted))}")
                try:
                    page = ctx.new_page()
                    hops = []
                    page.on("request", lambda r: r.is_navigation_request()
                            and hops.append((r.url, r.all_headers().get("sec-fetch-site"))))
                    page.goto(f"http://localhost:{q}/redirect")      # browser-initiated, like a mail link
                    settled(page)
                    arrived = [s for u, s in hops if u.startswith(f"{app}/?path=")]
                    ok, detail = nothing_opened(page, planted)
                    return arrived == ["none"] and ok, f"arrived with {arrived} {detail}"
                finally:
                    srv.shutdown()
            case("5 external link 302 to /?path= (arrives as none): not opened, not remembered",
                 external_redirect)

            for n, host, kind in ((6, "localhost", "cross-site"), (7, "127.0.0.1", "same-site")):
                def linked(ctx, host=host):
                    page, redirects = link_from(host, ctx, f"{app}/?path={quote(str(planted))}")
                    ok, detail = nothing_opened(page, planted)
                    return bool(redirects) and ok, f"{redirects} {detail}"
                case(f"{n} link from {host} ({kind}): redirected, nothing opened or remembered", linked)

            def remembered(ctx):
                page, _ = open_mine(ctx)
                page.close()
                page, redirects = link_from("localhost", ctx, f"{app}/?path={quote(str(planted))}")
                ok = opened(page, mine.name)
                url, kept, info = state(page)
                return (bool(redirects) and ok and kept is None and no_session(planted),
                        f"{url} {kept} {info!r}")
            case("8 cross-site link with a file open: the user's file is shown, not the linked one",
                 remembered)

            def old_keys(ctx):
                page = ctx.new_page()
                page.goto(f"{app}/")
                for k in (KEY, *OLD_KEYS):
                    page.evaluate(f"localStorage.setItem({k!r}, {str(planted)!r})")
                page.reload()
                settled(page)
                ok, detail = nothing_opened(page, planted)
                old = [page.evaluate(f"localStorage.getItem({k!r})") for k in (KEY, *OLD_KEYS)]
                boxes = page.locator("#path, #insPath").count()
                return ok and old == [None] * 3 and boxes == 0, f"{detail} old={old}"
            case("9 paths under the old keys: not opened, keys removed", old_keys)

            def headers(ctx):
                r = ctx.new_page().goto(f"{app}/")
                h = r.headers
                return (h.get("x-frame-options") == "DENY"
                        and h.get("content-security-policy") == "frame-ancestors 'none'"), \
                    f"{h.get('x-frame-options')} | {h.get('content-security-policy')}"
            case("10 page has X-Frame-Options DENY and CSP frame-ancestors 'none'", headers)

            def framed(ctx):
                page, ok = open_mine(ctx)                  # an open file the framed page would show
                page.close()
                if not ok:
                    return False, "could not open the file first"
                q, srv = foreign_site(f'<iframe id="f" src="{app}/"></iframe>')
                try:
                    page = ctx.new_page()
                    loaded, opens = [], []
                    page.on("response", lambda r: r.url == f"{app}/" and loaded.append(r.status))
                    ctx.on("request", lambda r: r.method == "POST" and r.url == f"{app}/open"
                           and opens.append(r.url))
                    page.goto(f"http://localhost:{q}/")
                    page.wait_for_load_state("networkidle")
                    page.wait_for_timeout(1000)           # give a page that did load time to call /open
                    has_ui = page.frame_locator("#f").locator("#docinfo").count() > 0
                    return (bool(loaded) and not has_ui and not opens,
                            f"responses={loaded} page shown in frame={has_ui} POST /open={len(opens)}")
                finally:
                    srv.shutdown()
            case("11 page in another site's iframe, a file open: refused, no POST /open", framed)
            browser.close()
    oks = [ok for _, ok, _ in origin_accept.results]
    print(f"{sum(oks)}/{len(oks)} passed")
    sys.exit(0 if all(oks) else 1)


if __name__ == "__main__":
    main()
