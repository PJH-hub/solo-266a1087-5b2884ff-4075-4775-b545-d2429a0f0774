"""Self-tests for the minimizer engine and subprocess runner.

Run with:  python -m unittest discover -s tests -t .
These tests build their own temporary unittest trees and point the app config
at them, so they do not depend on the shipped sample suite.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app import config, database, engine  # noqa: E402

RUNNER = REPO_ROOT / "app" / "runner.py"

POLLUTION_TREE = {
    "tests_pkg/__init__.py": "",
    "tests_pkg/state.py": (
        "ENV_INITIALIZED = False\n"
        "ACCOUNT_CREATED = False\n"
    ),
    # noise prefixes
    "tests_pkg/test_noise.py": (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_n1(self): self.assertEqual(1, 1)\n"
        "    def test_n2(self): self.assertTrue(True)\n"
    ),
    # polluting prefixes
    "tests_pkg/test_env.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_env(self): state.ENV_INITIALIZED = True\n"
    ),
    "tests_pkg/test_acct.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_acct(self):\n"
        "        if state.ENV_INITIALIZED:\n"
        "            state.ACCOUNT_CREATED = True\n"
    ),
    # target
    "tests_pkg/test_target.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_target(self):\n"
        "        self.assertEqual(\n"
        "            1 if state.ACCOUNT_CREATED else 0, 0,\n"
        "            'no account expected')\n"
    ),
}

CRASH_TREE = {
    "crash_pkg/__init__.py": "",
    "crash_pkg/test_crash.py": (
        "import os, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_dies(self): os.kill(os.getpid(), 9)\n"
    ),
}

TIMEOUT_TREE = {
    "slow_pkg/__init__.py": "",
    "slow_pkg/test_slow.py": (
        "import time, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_slow(self):\n"
        "        while True: time.sleep(5)\n"
    ),
}


def write_tree(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="ddm-selftest-tree-"))
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


def run_runner(root: Path, ids: list[str], timeout: int = 30) -> dict:
    workdir = tempfile.mkdtemp(prefix="ddm-selftest-work-")
    proc = subprocess.run(
        [sys.executable, "-I", str(RUNNER), "--root", str(root),
         "--workdir", workdir, "--ids", *ids],
        capture_output=True, text=True, timeout=timeout,
    )
    report = engine._extract_report(proc.stdout)
    assert report is not None, proc.stdout + proc.stderr
    report["_returncode"] = proc.returncode
    report["_stderr"] = proc.stderr
    return report


class RunnerSubprocessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = write_tree(POLLUTION_TREE)

    def test_target_alone_passes(self):
        report = run_runner(self.root, ["tests_pkg.test_target.T.test_target"])
        r = report["results"]["tests_pkg.test_target.T.test_target"]
        self.assertEqual(r["outcome"], "pass")

    def test_order_is_preserved_and_pollution_reproduces(self):
        ids = [
            "tests_pkg.test_noise.T.test_n1",
            "tests_pkg.test_noise.T.test_n2",
            "tests_pkg.test_env.T.test_env",
            "tests_pkg.test_acct.T.test_acct",
            "tests_pkg.test_target.T.test_target",
        ]
        report = run_runner(self.root, ids)
        # execution order must match the requested order exactly
        self.assertEqual(report["ran"], ids)
        target = report["results"][ids[-1]]
        self.assertEqual(target["outcome"], "fail")
        self.assertIn("test_target.py", target["fingerprint"]["location"])
        self.assertEqual(target["fingerprint"]["exc_type"], "AssertionError")

    def test_partial_prefix_does_not_pollute(self):
        # env without account creation -> target stays green
        report = run_runner(self.root, [
            "tests_pkg.test_env.T.test_env",
            "tests_pkg.test_target.T.test_target",
        ])
        r = report["results"]["tests_pkg.test_target.T.test_target"]
        self.assertEqual(r["outcome"], "pass")

    def test_unknown_id_is_reported_missing(self):
        report = run_runner(self.root, ["tests_pkg.nope.DoesNot.exist"])
        self.assertIn("tests_pkg.nope.DoesNot.exist", report["missing"])


class VerdictClassificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pollution_root = write_tree(POLLUTION_TREE)
        cls.crash_root = write_tree(CRASH_TREE)
        cls.timeout_root = write_tree(TIMEOUT_TREE)
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-selftest-db-"))
        config.DB_PATH = cls.tmp / "t.db"
        database.init_db()

    def _attempt(self, root, sequence, expected=None, timeout=10):
        old_root = config.TEST_ROOT
        config.TEST_ROOT = root
        try:
            job_id = database.create_job(sequence[-1], sequence[:-1], 50, timeout)
            rec = engine.run_attempt(
                job_id, 1, engine.PHASE_BASELINE, sequence, timeout,
                self.tmp / "work", expected,
            )
        finally:
            config.TEST_ROOT = old_root
        return rec

    def test_reproduced_vs_not_reproduced_fingerprint_match(self):
        target = "tests_pkg.test_target.T.test_target"
        full = [
            "tests_pkg.test_env.T.test_env",
            "tests_pkg.test_acct.T.test_acct",
            target,
        ]
        rec = self._attempt(self.pollution_root, full)
        self.assertEqual(rec["verdict"], "reproduced")
        fp = rec["fingerprint"]

        # same sequence without polluters -> target passes -> not_reproduced
        rec2 = self._attempt(self.pollution_root, [target], expected=fp)
        self.assertEqual(rec2["verdict"], "not_reproduced")
        self.assertTrue(rec2["target_ran"])

    def test_crash_is_undetermined(self):
        rec = self._attempt(
            self.crash_root, ["crash_pkg.test_crash.T.test_dies"], timeout=10
        )
        self.assertEqual(rec["verdict"], "crashed")
        self.assertFalse(rec["target_ran"])

    def test_timeout_is_undetermined(self):
        rec = self._attempt(
            self.timeout_root, ["slow_pkg.test_slow.T.test_slow"], timeout=2
        )
        self.assertEqual(rec["verdict"], "timeout")
        self.assertFalse(rec["target_ran"])


class EndToEndEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = write_tree(POLLUTION_TREE)
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-selftest-e2e-"))
        config.DB_PATH = cls.tmp / "e2e.db"
        config.TEST_ROOT = cls.root
        database.init_db()

    def test_full_minimization_and_itemwise_verification(self):
        target = "tests_pkg.test_target.T.test_target"
        prefixes = [
            "tests_pkg.test_noise.T.test_n1",
            "tests_pkg.test_noise.T.test_n2",
            "tests_pkg.test_env.T.test_env",
            "tests_pkg.test_acct.T.test_acct",
        ]
        job_id = database.create_job(target, prefixes, 40, 30)
        row = database.get_job(job_id)
        engine.process_job(row)

        job = database.get_job(job_id)
        self.assertEqual(job["status"], engine.JOB_REPRODUCED,
                         job["note"])
        shortest = json.loads(job["shortest_json"])
        self.assertEqual(shortest, [
            "tests_pkg.test_env.T.test_env",
            "tests_pkg.test_acct.T.test_acct",
            target,
        ])
        verification = json.loads(job["verification_json"])
        self.assertEqual(len(verification), 2)
        for item in verification:
            self.assertFalse(item["reproduces_after_removal"])
            self.assertTrue(item["necessary"])
            self.assertEqual(item["verdict"], "not_reproduced")

        attempts = database.list_attempts(job_id)
        # baseline + at least one minimize attempt per removed/kept prefix +
        # two item-wise verifications
        self.assertGreaterEqual(len(attempts), 1 + 4 + 2)
        verdicts = [a["verdict"] for a in attempts]
        self.assertEqual(verdicts[0], "reproduced")
        # every attempt must have used a distinct workdir
        workdirs = [a["workdir"] for a in attempts]
        self.assertEqual(len(workdirs), len(set(workdirs)))

    def test_baseline_not_reproduced_job_short_circuits(self):
        target = "tests_pkg.test_target.T.test_target"
        job_id = database.create_job(target, [], 10, 30)
        engine.process_job(database.get_job(job_id))
        job = database.get_job(job_id)
        self.assertEqual(job["status"], engine.JOB_NOT_REPRODUCED)
        self.assertIsNone(job["shortest_json"])
        self.assertEqual(len(database.list_attempts(job_id)), 1)

    def test_budget_exhaustion_during_minimization(self):
        target = "tests_pkg.test_target.T.test_target"
        prefixes = [
            "tests_pkg.test_noise.T.test_n1",
            "tests_pkg.test_noise.T.test_n2",
            "tests_pkg.test_env.T.test_env",
            "tests_pkg.test_acct.T.test_acct",
        ]
        # baseline(1) + only one further attempt -> cannot finish minimizing
        job_id = database.create_job(target, prefixes, 2, 30)
        engine.process_job(database.get_job(job_id))
        job = database.get_job(job_id)
        self.assertEqual(job["status"], engine.JOB_BUDGET_EXHAUSTED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
