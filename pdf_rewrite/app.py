"""Native-window app: local server plus one AppKit/WebKit window.

Starts the local server on 127.0.0.1 (7788, or the next free port), waits until
it listens, then hands the main thread to pdf_rewrite.window.  The window owns
the menu, Dock icon, file dialogs and the WKWebView showing our own page; the
browser is no longer opened.

Logs go to ~/Library/Logs/PDF改字/server.log.

Built into PDF改字.app by scripts/make_app.sh; `python -m pdf_rewrite.app` runs it
from source.
"""
from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

APP_NAME = "PDF改字"
LOG_DIR = Path(os.environ.get("PDF_REWRITE_LOG_DIR",
                              Path.home() / "Library" / "Logs" / APP_NAME))
LOG_FILE = LOG_DIR / "server.log"
DATA_DIR = Path(os.environ.get("PDF_REWRITE_DATA_DIR",
                               Path.home() / "Library" / "Application Support" / APP_NAME))
FIRST_PORT = int(os.environ.get("PDF_REWRITE_PORT", "7788"))
JOIN_TIMEOUT = 5.0                                       # seconds to wait for uvicorn on quit

log = logging.getLogger("pdf_rewrite.app")
_shut = threading.Event()                                # set once the first quit path ran
_shut_lock = threading.Lock()                            # never taken in a signal handler
_sigterm = False                                         # set by the SIGTERM handler, nothing else


def _setup_logging() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    # A --windowed bundle has no stdout/stderr (None); anything printed would crash.
    if sys.stdout is None or sys.stderr is None:
        stream = open(LOG_FILE, "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8")])


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # As uvicorn binds: a port whose last connections linger in TIME_WAIT
        # (an app just quit) is free; one another process listens on is not.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def free_port(start: int = FIRST_PORT, tries: int = 50) -> int:
    for port in range(start, start + tries):
        if _port_free(port):
            return port
    raise RuntimeError(f"no free port in {start}..{start + tries - 1}")


def _shutdown(srv, thread: threading.Thread, port: int, how: str) -> None:
    """Stop the server and log whether the port came free. Runs once: quitting
    from the menu, the system and a signal can all reach it.
    how: "menu", "system" (Cmd-Q, logout), "signal" (SIGTERM)."""
    if _shut.is_set():                      # a second caller must not take the lock
        return                             # (a signal may arrive while it is held)
    with _shut_lock:
        if _shut.is_set():
            return
        _shut.set()
    log.info("quit (%s)", how)
    srv.should_exit = True
    thread.join(timeout=JOIN_TIMEOUT)
    if thread.is_alive():
        log.warning("server still running after %g s", JOIN_TIMEOUT)
    if _port_free(port):
        log.info("port %d released", port)
    else:
        log.warning("port %d still busy", port)


def install_sigterm() -> None:
    """Only set a flag; the window's timer does the shutdown on the main thread."""
    def on_sigterm(signum, frame):
        # Runs on the main thread between any two bytecodes, possibly inside a
        # quit holding _shut_lock or waiting in join: take no lock here.
        global _sigterm
        _sigterm = True

    signal.signal(signal.SIGTERM, on_sigterm)


def take_sigterm() -> bool:
    """Read and clear the SIGTERM flag."""
    global _sigterm
    flagged, _sigterm = _sigterm, False
    return flagged


def main() -> None:
    _setup_logging()
    import uvicorn

    from . import __version__, server, window

    port = free_port()
    server.current_port = port
    server.data_dir = DATA_DIR
    server.file_picker = window.file_picker
    url = f"http://127.0.0.1:{port}"
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port,
                                        log_config=None, log_level="info",
                                        access_log=False))       # one line per page image otherwise
    thread = threading.Thread(target=srv.run, name="server", daemon=True)
    thread.start()
    log.info("%s %s started on port %d (%s)", APP_NAME, __version__, port, url)
    while not srv.started:
        if not thread.is_alive():
            log.error("server failed to start on port %d", port)
            return
        time.sleep(0.05)
    install_sigterm()
    window.run(srv, thread, port)


if __name__ == "__main__":
    main()