import importlib.util
import marshal
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import cli
from src.pyc_decompiler import decompile_pyc_file


def _write_pyc(src: str, pyc_path: Path) -> None:
    code = compile(src, "<test>", "exec")
    header = importlib.util.MAGIC_NUMBER + struct.pack("<III", 0, 0, 0)
    pyc_path.write_bytes(header + marshal.dumps(code))


class TestNuitkadecFixes(unittest.TestCase):
    def test_pyc_decompiler_preserves_if_else_branches(self) -> None:
        src = """
def classify(x):
    if x > 10:
        return "big"
    elif x > 0:
        return "small"
    else:
        return "nonpos"

def nested(a, b):
    if a > 0:
        if b > 0:
            return a + b
        else:
            return a - b
    return 0
"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            pyc_path = tmp_path / "sample.pyc"
            py_out = tmp_path / "sample_dec.py"
            _write_pyc(src, pyc_path)

            self.assertTrue(decompile_pyc_file(pyc_path, py_out))
            decompiled = py_out.read_text(encoding="utf-8")

            ns_orig: dict = {}
            ns_dec: dict = {}
            exec(compile(src, "<orig>", "exec"), ns_orig)
            exec(compile(decompiled, "<dec>", "exec"), ns_dec)

            for x in (-5, 0, 1, 10, 11, 42):
                self.assertEqual(ns_dec["classify"](x), ns_orig["classify"](x))
            for a, b in ((-1, 5), (3, -2), (3, 4)):
                self.assertEqual(ns_dec["nested"](a, b), ns_orig["nested"](a, b))

    def test_pyc_decompiler_preserves_for_loop(self) -> None:
        src = """
def sum_pos(nums):
    total = 0
    for n in nums:
        if n > 0:
            total = total + n
    return total
"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            pyc_path = tmp_path / "loop.pyc"
            py_out = tmp_path / "loop_dec.py"
            _write_pyc(src, pyc_path)

            self.assertTrue(decompile_pyc_file(pyc_path, py_out))
            decompiled = py_out.read_text(encoding="utf-8")

            ns_orig: dict = {}
            ns_dec: dict = {}
            exec(compile(src, "<orig>", "exec"), ns_orig)
            exec(compile(decompiled, "<dec>", "exec"), ns_dec)
            self.assertEqual(ns_dec["sum_pos"]([-3, 2, -1, 5, 0]), ns_orig["sum_pos"]([-3, 2, -1, 5, 0]))

    def test_pyc_decompiler_preserves_ternary_and_or(self) -> None:
        src = """
def pick(x):
    return 10 if x else 20

def both(x, y):
    return x and y

def either(x, y):
    return x or y

def combo(a, b, c):
    return (a and b) or c

def count_up(n):
    i = 0
    total = 0
    while i < n:
        total = total + i
        i = i + 1
    return total
"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            pyc_path = tmp_path / "exprs.pyc"
            py_out = tmp_path / "exprs_dec.py"
            _write_pyc(src, pyc_path)

            self.assertTrue(decompile_pyc_file(pyc_path, py_out))
            decompiled = py_out.read_text(encoding="utf-8")

            ns_orig: dict = {}
            ns_dec: dict = {}
            exec(compile(src, "<orig>", "exec"), ns_orig)
            exec(compile(decompiled, "<dec>", "exec"), ns_dec)

            for x in (True, False, 0, 1, "", "hi"):
                self.assertEqual(ns_dec["pick"](x), ns_orig["pick"](x))
            for x in (0, 1, "", "a"):
                for y in (0, 2, "", "b"):
                    self.assertEqual(ns_dec["both"](x, y), ns_orig["both"](x, y))
                    self.assertEqual(ns_dec["either"](x, y), ns_orig["either"](x, y))
            for a in (0, 1):
                for b in (0, 2):
                    for c in (0, 3):
                        self.assertEqual(ns_dec["combo"](a, b, c), ns_orig["combo"](a, b, c))
            for n in (0, 1, 5):
                self.assertEqual(ns_dec["count_up"](n), ns_orig["count_up"](n))

    def test_cli_returns_nonzero_when_native_recovery_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            dummy_bin = tmp_path / "app.elf"
            dummy_bin.write_bytes(b"\x7fELF" + b"\x00" * 64)
            out_dir = tmp_path / "out"
            calls = []

            def fake_run_engine(args):
                calls.append(args)
                return 1 if "--ndx" in args else 0

            with mock.patch.object(cli, "run_engine", side_effect=fake_run_engine):
                with mock.patch.object(sys, "argv", ["decompile.py", str(dummy_bin), "-o", str(out_dir)]):
                    rc = cli.main()
            self.assertEqual(rc, 1)
            self.assertTrue(any("--ndx" in c for c in calls))

    def test_cli_returns_nonzero_for_missing_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [sys.executable, "decompile.py", str(Path(td) / "missing.bin")],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
