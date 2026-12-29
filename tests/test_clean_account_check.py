"""scripts/clean_account_check.sh on fake macOS commands (runs on Linux).

The commands the script calls (xcode-select, sw_vers, xattr, codesign, open,
pgrep, lsof, curl) are small shell stubs in a temporary bin/ put first on PATH;
HOME is a temporary directory. Nothing real is launched, signed, or deleted.
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "clean_account_check.sh"
APP = "PDF改字"

STUBS = {
    "xcode-select": 'echo "xcode-select: error: unable to get active developer directory" >&2; exit 2',
    "sw_vers": "echo 15.0",
    "xattr": "exit 1",
    "codesign": '[ "$1" = -dv ] && echo "Signature=adhoc" >&2; exit 0',
    # open: the app starts (pgrep sees it) and, if the case says so, writes its start line
    "open": '[ -f "$FAKE/no_start" ] || touch "$FAKE/running"\n'
            '[ -f "$FAKE/start_line" ] && cat "$FAKE/start_line" >> "$HOME/Library/Logs/PDF改字/server.log"\n'
            'exit 0',
    "pgrep": '[ -f "$FAKE/running" ] && case "$*" in *"/Contents/MacOS/"*) echo 4242; exit 0;; esac; exit 1',
    # lsof -a -p <pid> ...: only this process's sockets
    "lsof": 'case "$*" in *"-p 4242"*) ;; *) exit 1;; esac\n'
            '[ -f "$FAKE/running" ] || exit 1\n'
            'echo "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME"\n'
            'while read -r a; do echo "PDF改字 4242 u 5u IPv4 0x1 0t0 TCP $a (LISTEN)"; done < "$FAKE/listen"',
    "curl": 'for a; do u=$a; done; p=${u#http://127.0.0.1:}; p=${p%%/*}\n'
            '[ -f "$FAKE/health_$p" ] && { cat "$FAKE/health_$p"; exit 0; }; exit 7',
}

GOOD = '{"version":"0.5.0","port":7789,"fonts_missing":[]}'


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class CleanAccountCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin, self.fake, self.home = self.tmp / "bin", self.tmp / "fake", self.tmp / "home"
        for d in (self.bin, self.fake, self.home / "Library" / "Logs" / APP, self.tmp / f"{APP}.app"):
            d.mkdir(parents=True)
        for name, body in STUBS.items():
            f = self.bin / name
            f.write_text("#!/bin/bash\n" + body + "\n")
            f.chmod(0o755)
        self.log = self.home / "Library" / "Logs" / APP / "server.log"
        # defaults: ours on 7789, healthy, writes its start line
        self.set(listen="127.0.0.1:7789\n", health_7789=GOOD,
                 start_line=f"2026 INFO pdf_rewrite.app: {APP} 0.5.0 started on port 7789 (http://127.0.0.1:7789)\n")

    def set(self, **files):
        for k, v in files.items():
            (self.fake / k).write_text(v)

    def run_check(self):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "FAKE": str(self.fake),
               "CLEAN_CHECK_WAIT": "2", "LANG": os.environ.get("LANG", "C.UTF-8")}
        p = subprocess.run(["bash", str(SCRIPT), str(self.tmp / f"{APP}.app")],
                           capture_output=True, text=True, env=env, timeout=60)
        return p.returncode, p.stdout

    def fails(self, out):
        return [l for l in out.splitlines() if l.startswith("FAIL")]

    def test_all_pass(self):
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fails(out), [])
        self.assertIn("PASS  fonts_missing: none", out)
        self.assertIn("PASS  lsof: pid 4242 listens only on 127.0.0.1:7789", out)

    def test_other_instance_on_7788_is_not_read(self):
        # something else answers /health on 7788 (with missing fonts); ours is 7789
        self.set(health_7788='{"version":"0.4.0","port":7788,"fonts_missing":["宋体"]}')
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertIn("port 7789", out)
        self.assertNotIn("宋体", out)

    def test_ours_silent_other_answers(self):
        (self.fake / "health_7789").unlink()
        self.set(health_7788=GOOD.replace("7789", "7788"))
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        self.assertTrue(any("no /health on a port it listens on" in l for l in self.fails(out)), out)

    def test_unparseable_health_fails(self):
        for bad in ('{"version": "0.5.0", "port": 7789, "fonts_missing": []}',     # not compact
                    '{"version":"0.5.0","port":7789,"fonts_missing":"none"}',
                    '{"port":7789,"fonts_missing":[]}'):
            with self.subTest(bad=bad):
                (self.fake / "running").unlink(missing_ok=True)
                self.set(health_7789=bad)
                code, out = self.run_check()
                self.assertEqual(code, 1, out)
                self.assertTrue(any("does not parse" in l for l in self.fails(out)), out)
                self.assertNotIn("PASS  fonts_missing", out)

    def test_missing_fonts_fail(self):
        self.set(health_7789='{"version":"0.5.0","port":7789,"fonts_missing":["微软雅黑","宋体"]}')
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn('FAIL  fonts_missing: ["微软雅黑","宋体"]', out)

    def test_health_port_mismatch_fails(self):
        self.set(health_7789=GOOD.replace('"port":7789', '"port":7790'))
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  /health says port 7790, the process listens on 7789", out)

    def test_old_start_line_does_not_count(self):
        self.log.write_text(f"old INFO pdf_rewrite.app: {APP} 0.4.0 started on port 7789 (x)\n")
        (self.fake / "start_line").unlink()        # this launch writes nothing
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        self.assertTrue(any("log: no new 'started on port 7789'" in l for l in self.fails(out)), out)

    def test_new_start_line_after_old_ones(self):
        self.log.write_text("old 1\nold 2 started on port 7788 (x)\n")
        code, out = self.run_check()
        self.assertEqual(code, 0, out)

    def test_listen_any_fails(self):
        self.set(listen="127.0.0.1:7789\n*:7789\n")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertTrue(any("listens on 127.0.0.1:7789 *:7789" in l for l in self.fails(out)), out)

    def test_already_running_fails(self):
        self.set(running="")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("already running (pid 4242)", out)

    def test_app_never_starts(self):
        self.set(no_start="")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertTrue(any("no process of" in l for l in self.fails(out)), out)

    def test_script_deletes_nothing(self):
        # read-only: no rm / account tools anywhere in the script
        text = SCRIPT.read_text()
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        for word in (r"\brm\b", r"\brmdir\b", r"\bsysadminctl\b", r"\bdscl\b", r"\bunlink\b",
                     r"\bmv\b", r"\bsudo\b", r"xattr\s+-[dwc]", r"\bkill\b"):
            self.assertIsNone(re.search(word, code), word)
        # python3 is looked up (command -v), never run: no command starts with it or "$py"
        for line in code.splitlines():
            self.assertIsNone(re.search(r'(^|[;&|(]|\$\()\s*("\$py"|\$py\b|(/usr/bin/)?python3?\b)', line.strip()),
                              line)


if __name__ == "__main__":
    unittest.main()
