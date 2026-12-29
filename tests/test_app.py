"""Starting and quitting the app (pdf_rewrite/app.py): _shutdown, _port_free, settings.

Runs on any OS (the window itself is only imported by main()); _shutdown is also
tried against a real uvicorn server on a free 127.0.0.1 port. The SIGTERM tests send a real SIGTERM, but only to a child
python process running this file with --child (a hang there is a timeout here,
not a hung suite).
"""
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from pdf_rewrite import app  # noqa: E402


def _listener() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen()
    return s


class FakeServer:
    """uvicorn.Server stand-in: run() returns once should_exit is set (or never, if stubborn)."""

    def __init__(self, config=None, stubborn=False):
        self.should_exit = False
        self.stubborn = stubborn
        self.stop = threading.Event()        # lets a stubborn one end after the test

    def run(self):
        while not (self.should_exit and not self.stubborn) and not self.stop.is_set():
            self.stop.wait(0.01)


def _thread(srv) -> threading.Thread:
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    return t


def _reset():
    app._shut.clear()
    app._sigterm = False


class Base(unittest.TestCase):
    def setUp(self):
        _reset()
        self.addCleanup(_reset)


class PortFree(Base):
    def test_free_and_busy(self):
        s = _listener()
        port = s.getsockname()[1]
        try:
            self.assertFalse(app._port_free(port))
        finally:
            s.close()
        self.assertTrue(app._port_free(port))

    def test_free_port_skips_busy(self):
        s = _listener()
        try:
            port = s.getsockname()[1]
            got = app.free_port(port, tries=5)
            self.assertNotEqual(got, port)
            self.assertTrue(port < got < port + 5)
        finally:
            s.close()


    def test_time_wait_counts_free(self):
        # An app that just quit leaves its accepted connections in TIME_WAIT on its
        # port; the next start must still get that port (needs SO_REUSEADDR). The
        # listener sets it too, as uvicorn's does (asyncio's default on Unix): Linux
        # reuses a TIME_WAIT port only when both sockets have it.
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        c = socket.create_connection(("127.0.0.1", port))
        a, _ = s.accept()
        a.close()                            # server side closes first -> TIME_WAIT on port
        s.close()
        c.recv(1)
        c.close()
        if shutil.which("ss"):               # Linux: the case under test really is set up
            out = subprocess.run(["ss", "-tan", f"sport = :{port}"], capture_output=True, text=True).stdout
            self.assertIn("TIME-WAIT", out)
        self.assertTrue(app._port_free(port))


class Shutdown(Base):
    def test_real_uvicorn_released_once(self):
        import uvicorn
        from fastapi import FastAPI
        port = app.free_port(7850, tries=50)
        srv = uvicorn.Server(uvicorn.Config(FastAPI(), host="127.0.0.1", port=port,
                                            log_config=None, log_level="warning"))
        t = _thread(srv)
        for _ in range(200):                 # until it listens
            if srv.started:
                break
            threading.Event().wait(0.02)
        self.assertTrue(srv.started)
        self.assertFalse(app._port_free(port))
        with self.assertLogs("pdf_rewrite.app", "INFO") as cm:
            app._shutdown(srv, t, port, "menu")
        self.assertEqual([r.getMessage() for r in cm.records],
                         ["quit (menu)", f"port {port} released"])
        self.assertFalse(t.is_alive())
        # before_quit fires after the menu's 退出: nothing more is logged or done
        with self.assertNoLogs("pdf_rewrite.app"):
            app._shutdown(srv, t, port, "system")
            app._shutdown(srv, t, port, "signal")

    def test_still_busy(self):
        s = _listener()                      # someone else listens on the port
        port = s.getsockname()[1]
        try:
            srv = FakeServer()
            t = _thread(srv)
            with self.assertLogs("pdf_rewrite.app", "INFO") as cm:
                app._shutdown(srv, t, port, "signal")
        finally:
            s.close()
        self.assertTrue(srv.should_exit)
        self.assertEqual([r.getMessage() for r in cm.records],
                         ["quit (signal)", f"port {port} still busy"])
        self.assertEqual(cm.records[-1].levelname, "WARNING")

    def test_server_still_running(self):
        port = app.free_port(7850, tries=50)
        srv = FakeServer(stubborn=True)
        t = _thread(srv)
        self.addCleanup(srv.stop.set)
        with mock.patch.object(app, "JOIN_TIMEOUT", 0.2), \
                self.assertLogs("pdf_rewrite.app", "INFO") as cm:
            app._shutdown(srv, t, port, "system")
        self.assertEqual([r.getMessage() for r in cm.records],
                         ["quit (system)", "server still running after 0.2 s", f"port {port} released"])

    def test_concurrent_calls_run_once(self):
        port = app.free_port(7850, tries=50)
        srv = FakeServer()
        t = _thread(srv)
        with self.assertLogs("pdf_rewrite.app", "INFO") as cm:
            callers = [threading.Thread(target=app._shutdown, args=(srv, t, port, how))
                       for how in ("menu", "system", "signal") * 3]
            for c in callers:
                c.start()
            for c in callers:
                c.join()
        quits = [r.getMessage() for r in cm.records if r.getMessage().startswith("quit")]
        self.assertEqual(len(quits), 1)


class Settings(Base):
    def test_folders_and_port_from_the_environment(self):
        code = ("from pdf_rewrite import app; "
                "print(app.LOG_FILE, app.DATA_DIR, app.FIRST_PORT, sep='\\n')")
        env = {**os.environ, "PDF_REWRITE_LOG_DIR": "/x/log", "PDF_REWRITE_DATA_DIR": "/x/data",
               "PDF_REWRITE_PORT": "7901"}

        def run(env):
            return subprocess.run([sys.executable, "-c", code], cwd=HERE.parent, env=env,
                                  capture_output=True, text=True, check=True).stdout.split("\n")[:3]
        self.assertEqual(run(env), ["/x/log/server.log", "/x/data", "7901"])
        plain = {k: v for k, v in os.environ.items() if not k.startswith("PDF_REWRITE_")}
        home = Path.home()
        self.assertEqual(run(plain), [str(home / "Library/Logs/PDF改字/server.log"),
                                      str(home / "Library/Application Support/PDF改字"), "7788"])

    def test_no_menu_bar_or_browser_left(self):
        src = Path(app.__file__).read_text(encoding="utf-8")
        for word in ("rumps", "webbrowser", "0.0.0.0"):
            self.assertNotIn(word, src)


class MainWiring(Base):
    """main() with the window and uvicorn stubbed: what is served, where, and what the window gets."""

    def _main(self, started=True):
        from pdf_rewrite import server
        config, window = {}, types.ModuleType("pdf_rewrite.window")
        window.run = mock.Mock(name="run")
        window.file_picker = mock.Mock(name="file_picker")
        uvicorn = types.ModuleType("uvicorn")
        uvicorn.Config = lambda app_, **k: config.update(k, app=app_, current_port=server.current_port)

        class Server(FakeServer):
            def __init__(self, cfg):
                super().__init__()
                self.started = started
                self.should_exit = not started      # one that cannot start returns at once

        uvicorn.Server = Server
        import pdf_rewrite
        with mock.patch.dict(sys.modules, {"uvicorn": uvicorn, "pdf_rewrite.window": window}), \
                mock.patch.object(pdf_rewrite, "window", window, create=True), \
                mock.patch.object(app, "_setup_logging"), mock.patch.object(app, "install_sigterm"), \
                mock.patch.object(server, "current_port", None), \
                mock.patch.object(server, "data_dir", None), \
                mock.patch.object(server, "file_picker", None):
            app.main()
            config["picker"] = server.file_picker
        if window.run.called:
            window.run.call_args[0][0].stop.set()
        return config, window

    def test_binds_loopback_only(self):
        from pdf_rewrite import server
        config, window = self._main()
        self.assertEqual(config["host"], "127.0.0.1")
        self.assertIs(config["app"], server.app)
        self.assertEqual(config["current_port"], config["port"])   # /health reports this one
        self.assertIs(config["picker"], window.file_picker)
        window.run.assert_called_once()
        self.assertEqual(window.run.call_args[0][2], config["port"])

    def test_no_window_when_the_server_cannot_start(self):
        with self.assertLogs(app.log, "ERROR"):
            _, window = self._main(started=False)
        window.run.assert_not_called()


# --- real SIGTERM in a child process -------------------------------------------------

class _SignalInsideLock:
    """_shut_lock stand-in that delivers SIGTERM to this process while it is held."""

    def __init__(self):
        self.lock = threading.Lock()

    def __enter__(self):
        self.lock.acquire()
        os.kill(os.getpid(), signal.SIGTERM)  # handler runs at the next bytecode, lock held
        return self

    def __exit__(self, *exc):
        self.lock.release()


class _SignalDuringJoin(FakeServer):
    """Server whose shutdown takes a moment, SIGTERM arriving while main() waits in join."""

    def run(self):
        while not self.should_exit:
            threading.Event().wait(0.01)
        os.kill(os.getpid(), signal.SIGTERM)
        threading.Event().wait(0.3)


def _child(case: str) -> None:
    """Quitting (applicationWillTerminate) with a real SIGTERM landing at a bad moment."""
    msgs = []
    h = logging.Handler()
    h.emit = lambda r: msgs.append(r.getMessage())
    app.log.addHandler(h)
    app.log.setLevel(logging.INFO)
    srv = _SignalDuringJoin() if case == "join" else FakeServer()
    t = _thread(srv)
    app.install_sigterm()
    if case == "lock":
        app._shut_lock = _SignalInsideLock()
    port = app.free_port(7850)
    app._shutdown(srv, t, port, "system")
    flagged = app.take_sigterm()             # what the timer asks each second
    if flagged:
        app._shutdown(srv, t, port, "signal")
    print(json.dumps(msgs + [f"flagged {flagged}, again {app.take_sigterm()}"]), flush=True)


class RealSigterm(unittest.TestCase):
    def run_child(self, case):
        try:
            p = subprocess.run([sys.executable, __file__, "--child", case],
                               capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            self.fail(f"{case}: hung (SIGTERM while quitting deadlocked)")
        self.assertEqual(p.returncode, 0, p.stderr)
        msgs = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(msgs.pop(), "flagged True, again False")
        self.assertEqual(msgs[0], "quit (system)")
        self.assertEqual(len([m for m in msgs if m.startswith("quit")]), 1, msgs)
        self.assertEqual(len([m for m in msgs if m.endswith(" released")]), 1, msgs)
        self.assertEqual(len(msgs), 2, msgs)

    def test_sigterm_while_quit_holds_lock(self):
        self.run_child("lock")

    def test_sigterm_while_quit_waits_in_join(self):
        self.run_child("join")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _child(sys.argv[2])
    else:
        unittest.main()
