"""Regression run: compile pdf_rewrite/*.py, then every tests/test_*.py (unittest).

    python tests/run_regress.py

Works on synthetic PDFs in temporary directories (tests/synth.py); samples/ is
not read or changed. Stops with an error, never a pass, when the synthetic PDFs
cannot be made (synth.font_ok). Exit 0 when everything passes, 1 otherwise.
"""
import py_compile
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import synth  # noqa: E402


def main() -> int:
    t0 = time.monotonic()
    bad = []
    for f in sorted((ROOT / "pdf_rewrite").glob("*.py")):
        try:
            py_compile.compile(str(f), doraise=True)
        except py_compile.PyCompileError as ex:
            bad.append(ex.msg)
    if bad:
        print("py_compile FAILED:\n" + "\n".join(bad))
        return 1
    print("py_compile: ok")

    ok, why = synth.font_ok()
    if not ok:
        print(f"ERROR: synthetic PDFs cannot be made, nothing tested: {why}")
        return 1
    print(f"font: {why}")

    suite = unittest.TestLoader().discover(str(HERE), "test_*.py", top_level_dir=str(HERE))
    result = unittest.TextTestRunner(verbosity=2, descriptions=False).run(suite)
    print(f"{time.monotonic() - t0:.1f} s")
    return 0 if result.wasSuccessful() and result.testsRun > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
