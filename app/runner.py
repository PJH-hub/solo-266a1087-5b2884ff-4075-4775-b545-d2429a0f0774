"""Subprocess entry point that runs one ordered unittest sequence.

The parent (engine.py) spawns a fresh interpreter for every attempt and
points it at a freshly created temporary working directory.  This script:

* adds the configured test root to ``sys.path`` so package / module imports
  behave like a normal unittest invocation from that tree;
* loads every requested dotted test id *individually* so the exact requested
  order is preserved (unittest otherwise sorts cases inside a class);
* runs them in a single TestResult, i.e. one process for prefix + target;
* prints a machine-readable JSON report delimited by marker lines, while
  keeping the normal unittest text output available for debugging.

The script is deliberately dependency-free and safe to run with ``python -I``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
import unittest

MARK_BEGIN = "@@@DDM_RESULT_BEGIN@@@"
MARK_END = "@@@DDM_RESULT_END@@@"


class CapturingResult(unittest.TextTestResult):
    """TextTestResult that also keeps the live exc_info per case."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exc_info_by_id = {}

    def addFailure(self, test, err):
        self.exc_info_by_id[test.id()] = err
        super().addFailure(test, err)

    def addError(self, test, err):
        self.exc_info_by_id[test.id()] = err
        super().addError(test, err)


def _first_user_frame(tb, test_root: str):
    """Return (relative_file, lineno) of the deepest frame inside test_root."""
    frames = traceback.extract_tb(tb)
    for frame in reversed(frames):
        if os.path.abspath(frame.filename).startswith(os.path.abspath(test_root)):
            rel = os.path.relpath(frame.filename, test_root)
            return f"{rel}:{frame.lineno}"
    if frames:
        return f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
    return "<no-frame>:0"


def _fingerprint(exc_tuple, test_root: str) -> dict:
    exc_type, exc_value, tb = exc_tuple
    location = _first_user_frame(tb, test_root)
    message = str(exc_value).splitlines()[0] if str(exc_value) else ""
    return {
        "location": location,
        "exc_type": exc_type.__name__ if exc_type else "Unknown",
        "message": message,
        "signature": f"{location}|{exc_type.__name__ if exc_type else 'Unknown'}|{message}",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--ids", nargs="+", required=True)
    args = parser.parse_args()

    test_root = os.path.abspath(args.root)
    # Tests use plain module imports (tests.test_x), so the root goes on path.
    if test_root not in sys.path:
        sys.path.insert(0, test_root)
    os.chdir(args.workdir)

    report = {
        "loaded": [],
        "missing": [],
        "ran": [],
        "results": {},
        "load_errors": [],
        "runner_error": None,
    }

    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for test_id in args.ids:
        try:
            test = loader.loadTestsFromName(test_id)
            count = test.countTestCases()
            failed = [
                c for c in _iter_cases(test)
                if isinstance(c, unittest.loader._FailedTest)
            ]
        except Exception:  # malformed id / import failure for this id
            report["missing"].append(test_id)
            report["load_errors"].append(
                {"id": test_id, "traceback": traceback.format_exc()}
            )
            continue
        if count == 0 or failed:
            # Unknown id / unimportable module: unittest wraps it in a
            # _FailedTest instead of raising.  Record it explicitly so the
            # parent can flag "target did not run".
            report["missing"].append(test_id)
            if failed:
                report["load_errors"].append(
                    {"id": test_id,
                     "traceback": str(getattr(failed[0], "_exception", failed[0]))}
                )
            continue
        suite.addTest(test)
        report["loaded"].append(test_id)

    all_cases = list(_iter_cases(suite))
    runner = unittest.TextTestRunner(
        stream=sys.stderr, verbosity=2, resultclass=CapturingResult
    )
    result = runner.run(suite)

    # Per-case outcome.  unittest stores (case, traceback) pairs; map them back
    # onto the dotted ids the parent asked for.
    failed_ids = {case.id(): tb for case, tb in result.failures}
    errored_ids = {case.id(): tb for case, tb in result.errors}
    skipped = {case.id() for case, _reason in result.skipped}

    for case in all_cases:
        cid = case.id()
        report["ran"].append(cid)
        if cid in failed_ids or cid in errored_ids:
            is_fail = cid in failed_ids
            tb_text = failed_ids[cid] if is_fail else errored_ids[cid]
            exc_tuple = result.exc_info_by_id.get(
                cid, (Exception, Exception("unknown"), None)
            )
            report["results"][cid] = {
                "outcome": "fail" if is_fail else "error",
                "traceback": tb_text,
                "fingerprint": _fingerprint(exc_tuple, test_root),
            }
        elif cid in skipped:
            report["results"][cid] = {"outcome": "skip", "traceback": ""}
        else:
            report["results"][cid] = {"outcome": "pass", "traceback": ""}

    report["success"] = result.wasSuccessful()
    print(MARK_BEGIN)
    print(json.dumps(report, ensure_ascii=False))
    print(MARK_END)
    return 0


def _iter_cases(suite):
    # TestSuite stores nested suites either as TestSuite instances or as
    # bound-method callables (added before the parent suite was started);
    # calling the latter yields the flattened children.  Plain TestCase
    # objects are simply yielded.
    for item in suite._tests:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_cases(item)
        elif isinstance(item, unittest.TestCase):
            yield item
        elif callable(item):
            for child in item():
                if isinstance(child, unittest.TestSuite):
                    yield from _iter_cases(child)
                elif child is not None:
                    yield child


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # A failure here means the harness itself broke; surface it as JSON so
        # the parent classifies it instead of seeing a bare crash.
        print(MARK_BEGIN)
        print(json.dumps({"runner_error": traceback.format_exc()}))
        print(MARK_END)
        sys.exit(2)
