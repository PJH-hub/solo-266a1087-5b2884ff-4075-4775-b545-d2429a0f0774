"""Recovery / restart-resume self-tests for the minimizer.

Covers the restart recovery contract:

* an attempt registered but never finished is reconciled to ``interrupted``
  and still consumes one budget slot;
* a stale ``running`` job is reclaimed at startup, keeps its id and cap, and
  continues from persisted records / checkpoint to a terminal state;
* databases written by the older version (no checkpoint column data) are
  reconstructed by replaying persisted verdicts;
* a budget-exhausted job page still lists the confirmed shortest sequence
  and clearly marks item-wise verification as incomplete.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app import config, database, engine  # noqa: E402
from app.web import create_app  # noqa: E402

RECOVERY_TREE = {
    "tests_pkg/__init__.py": "",
    "tests_pkg/state.py": (
        "ENV_INITIALIZED = False\n"
        "ACCOUNT_CREATED = False\n"
    ),
    "tests_pkg/test_noise.py": (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_n1(self): self.assertEqual(1, 1)\n"
        "    def test_n2(self): self.assertTrue(True)\n"
    ),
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
    "tests_pkg/test_target.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_target(self):\n"
        "        self.assertEqual(\n"
        "            1 if state.ACCOUNT_CREATED else 0, 0,\n"
        "            'no account expected')\n"
    ),
}

TARGET = "tests_pkg.test_target.T.test_target"
PREFIXES = [
    "tests_pkg.test_noise.T.test_n1",
    "tests_pkg.test_noise.T.test_n2",
    "tests_pkg.test_env.T.test_env",
    "tests_pkg.test_acct.T.test_acct",
]
EXPECTED_SHORTEST = [
    "tests_pkg.test_env.T.test_env",
    "tests_pkg.test_acct.T.test_acct",
    TARGET,
]

SAMPLE_TARGET = (
    "tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account"
)
SAMPLE_PREFIXES = [
    "tests.test_a_noise.TestNoise.test_01_sanity",
    "tests.test_a_noise.TestNoise.test_02_string_ops",
    "tests.test_a_noise.TestNoise.test_03_resets_own_state",
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
]
SAMPLE_SHORTEST = [
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
    SAMPLE_TARGET,
]


def write_tree(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="ddm-recovery-tree-"))
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


class RegistrationReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ddm-recovery-db-"))
        config.DB_PATH = self.tmp / "recovery.db"
        database.init_db()
        # Insert directly as 'running' so the shared worker thread (started by
        # the Flask-page test class in the same process) cannot claim it.
        with database.connect() as conn:
            cur = conn.execute(
                """INSERT INTO jobs(target, prefixes_json, max_attempts,
                                    timeout_seconds, status, created_at, updated_at)
                   VALUES (?, ?, 40, 30, 'running', ?, ?)""",
                (TARGET, json.dumps(PREFIXES),
                 database._now(), database._now()),
            )
            self.job_id = int(cur.lastrowid)

    def test_pending_row_is_marked_interrupted_and_kept(self):
        aid = database.register_attempt(
            self.job_id, 1, engine.PHASE_BASELINE, [*PREFIXES, TARGET]
        )
        rows = database.list_attempts(self.job_id)
        self.assertEqual(rows[0]["verdict"], "pending")

        reconciled = database.reconcile_pending_attempts()
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["id"], aid)
        self.assertEqual(reconciled[0]["job_id"], self.job_id)

        rows = database.list_attempts(self.job_id)
        self.assertEqual(len(rows), 1)  # the registered slot is retained
        self.assertEqual(rows[0]["verdict"], engine.VERDICT_INTERRUPTED)
        self.assertEqual(rows[0]["target_ran"], 0)
        self.assertIn("重启恢复", rows[0]["output"])
        # Reconciliation is idempotent.
        self.assertEqual(database.reconcile_pending_attempts(), [])


class RestartResumeTests(unittest.TestCase):
    """Simulate kill -9 while the very first baseline attempt is in flight."""

    @classmethod
    def setUpClass(cls):
        cls.root = write_tree(RECOVERY_TREE)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ddm-resume-"))
        config.DB_PATH = self.tmp / "resume.db"
        config.TEST_ROOT = self.root
        database.init_db()
        self.work = self.tmp / "work"

    def _insert_running_job(self, cap=40):
        # Insert directly in 'running' state (as a worker claim would leave it
        # after a kill).  The steady-state worker only claims 'queued' rows, so
        # this is race-free even when another test module started the global
        # worker thread in the same process.
        job_id = database.create_job(TARGET, PREFIXES, cap, 30)
        database.update_job(job_id, status="running")
        return job_id

    def test_startup_recovery_resumes_same_job_and_cap(self):
        job_id = self._insert_running_job()

        # The previous process registered the baseline attempt (seq 1) and was
        # killed before its result was written.
        database.register_attempt(
            job_id, 1, engine.PHASE_BASELINE, [*PREFIXES, TARGET]
        )

        # New process boots against the same volume.
        stale_ids = engine.startup_recover()
        self.assertEqual(stale_ids, [job_id])

        job = database.get_job(job_id)
        self.assertEqual(job["status"], "running")
        info = json.loads(job["recovery_info_json"])
        self.assertEqual(info["interrupted_attempts"], 1)
        self.assertEqual(info["max_attempts"], 40)
        self.assertEqual(job["restart_count"], 1)

        engine.run_job(job_id)

        final = database.get_job(job_id)
        self.assertEqual(final["id"], job_id)  # original task number kept
        self.assertEqual(final["max_attempts"], 40)  # original cap kept
        self.assertEqual(final["status"], engine.JOB_REPRODUCED, final["note"])
        self.assertEqual(final["verification_complete"], 1)

        shortest = json.loads(final["shortest_json"])
        self.assertEqual(shortest, EXPECTED_SHORTEST)
        verification = json.loads(final["verification_json"])
        self.assertEqual(len(verification), 2)
        self.assertTrue(all(v["necessary"] for v in verification))

        attempts = database.list_attempts(job_id)
        self.assertLessEqual(len(attempts), 40)  # budget never overrun
        self.assertEqual(attempts[0]["seq"], 1)
        self.assertEqual(attempts[0]["verdict"], engine.VERDICT_INTERRUPTED)
        # Numbering continues after the interrupted slot.
        self.assertEqual(attempts[1]["seq"], 2)
        self.assertEqual(attempts[1]["verdict"], engine.VERDICT_REPRODUCED)
        verdicts = [a["verdict"] for a in attempts]
        self.assertIn(engine.VERDICT_INTERRUPTED, verdicts)
        self.assertEqual(verdicts[-2:], ["not_reproduced", "not_reproduced"])

        # The recovery banner data is available to the page view.
        from app.web import _job_view
        view = _job_view(final)
        self.assertIn("自动续跑", view["recovery"]["message"])

    def test_old_volume_mid_minimization_replays_records(self):
        """A DB written by the pre-recovery version (no checkpoint) resumes."""
        job_id = self._insert_running_job(cap=40)
        fp = engine.run_attempt(
            job_id, 1, engine.PHASE_BASELINE, [*PREFIXES, TARGET],
            30, self.work, None,
        )["fingerprint"]
        # Three persisted records: baseline + two accepted noise deletions.
        engine.run_attempt(
            job_id, 2, engine.PHASE_MINIMIZE,
            ["tests_pkg.test_noise.T.test_n2",
             "tests_pkg.test_env.T.test_env",
             "tests_pkg.test_acct.T.test_acct", TARGET],
            30, self.work, fp,
        )
        engine.run_attempt(
            job_id, 3, engine.PHASE_MINIMIZE, EXPECTED_SHORTEST,
            30, self.work, fp,
        )
        # Process killed here; job row stays running, no checkpoint_json.
        self.assertIsNone(database.get_job(job_id)["checkpoint_json"])

        engine.run_job(job_id)

        final = database.get_job(job_id)
        self.assertEqual(final["status"], engine.JOB_REPRODUCED, final["note"])
        self.assertEqual(json.loads(final["shortest_json"]), EXPECTED_SHORTEST)
        attempts = database.list_attempts(job_id)
        # 3 replayed records + final scan of [env,acct] (2) + verify (2).
        self.assertEqual(len(attempts), 7)
        self.assertEqual(final["verification_complete"], 1)

    def test_resume_during_itemwise_verify_from_checkpoint(self):
        """Kill after one verify item + during the second: reuse the item,
        reconcile the pending verify row as interrupted, finish the rest."""
        job_id = self._insert_running_job(cap=40)
        fp = engine.run_attempt(
            job_id, 1, engine.PHASE_BASELINE, [*PREFIXES, TARGET],
            30, self.work, None,
        )["fingerprint"]
        # Complete minimization record set (noise deleted, both polluters kept).
        engine.run_attempt(job_id, 2, engine.PHASE_MINIMIZE,
                           [PREFIXES[1], PREFIXES[2], PREFIXES[3], TARGET],
                           30, self.work, fp)
        engine.run_attempt(job_id, 3, engine.PHASE_MINIMIZE, EXPECTED_SHORTEST,
                           30, self.work, fp)
        engine.run_attempt(job_id, 4, engine.PHASE_MINIMIZE,
                           [PREFIXES[3], TARGET], 30, self.work, fp)
        engine.run_attempt(job_id, 5, engine.PHASE_MINIMIZE,
                           [PREFIXES[2], TARGET], 30, self.work, fp)
        # First item-wise verification (remove env -> [acct, target]) completed
        # and was persisted incrementally with the checkpoint.
        item_env = engine._verdict_item(PREFIXES[2], "not_reproduced")
        engine.run_attempt(job_id, 6, engine.PHASE_VERIFY,
                           [PREFIXES[3], TARGET], 30, self.work, fp)
        checkpoint = {
            "version": 2, "stage": engine.STAGE_VERIFY,
            "current": [PREFIXES[2], PREFIXES[3]],
            "shortest_prefixes": [PREFIXES[2], PREFIXES[3]],
            "verify_items": [item_env],
        }
        database.save_checkpoint(job_id, checkpoint)
        database.update_job(
            job_id,
            shortest_json=json.dumps(EXPECTED_SHORTEST),
            verification_json=json.dumps([item_env]),
        )
        # Second verification (remove acct -> [env, target]) was registered
        # but the process was killed before its result landed.
        database.register_attempt(
            job_id, 7, engine.PHASE_VERIFY, [PREFIXES[2], TARGET]
        )

        stale = engine.startup_recover()
        self.assertEqual(stale, [job_id])
        engine.run_job(job_id)

        final = database.get_job(job_id)
        self.assertEqual(final["status"], engine.JOB_REPRODUCED, final["note"])
        self.assertEqual(final["verification_complete"], 1)
        verification = json.loads(final["verification_json"])
        self.assertEqual([v["removed"] for v in verification],
                         [PREFIXES[2], PREFIXES[3]])
        self.assertTrue(all(v["necessary"] for v in verification))

        attempts = database.list_attempts(job_id)
        self.assertEqual(len(attempts), 8)
        interrupted = [a for a in attempts
                       if a["verdict"] == engine.VERDICT_INTERRUPTED]
        self.assertEqual(len(interrupted), 1)
        self.assertEqual(interrupted[0]["seq"], 7)
        # The completed first verify item is reused: only one verify run for
        # the env-removal candidate (seq 6); the second item gets a fresh run.
        verify_rows = [a for a in attempts if a["phase"] == engine.PHASE_VERIFY
                       and a["verdict"] != engine.VERDICT_INTERRUPTED]
        self.assertEqual(len(verify_rows), 2)
        self.assertEqual([a["seq"] for a in verify_rows], [6, 8])

    def test_old_volume_after_minimize_reuses_decided_scan(self):
        """Persisted decisive verdicts are reused; only verify runs are new."""
        job_id = self._insert_running_job(cap=40)
        fp = engine.run_attempt(
            job_id, 1, engine.PHASE_BASELINE, [*PREFIXES, TARGET],
            30, self.work, None,
        )["fingerprint"]
        engine.run_attempt(
            job_id, 2, engine.PHASE_MINIMIZE,
            ["tests_pkg.test_noise.T.test_n2",
             "tests_pkg.test_env.T.test_env",
             "tests_pkg.test_acct.T.test_acct", TARGET],
            30, self.work, fp,
        )
        engine.run_attempt(
            job_id, 3, engine.PHASE_MINIMIZE, EXPECTED_SHORTEST,
            30, self.work, fp,
        )
        # Final no-change pass of the minimizer already recorded both removals
        # as not_reproduced, then the old process died before item-wise verify.
        engine.run_attempt(
            job_id, 4, engine.PHASE_MINIMIZE,
            ["tests_pkg.test_acct.T.test_acct", TARGET],
            30, self.work, fp,
        )
        engine.run_attempt(
            job_id, 5, engine.PHASE_MINIMIZE,
            ["tests_pkg.test_env.T.test_env", TARGET],
            30, self.work, fp,
        )

        engine.run_job(job_id)

        final = database.get_job(job_id)
        self.assertEqual(final["status"], engine.JOB_REPRODUCED, final["note"])
        attempts = database.list_attempts(job_id)
        # 5 old records + exactly 2 new item-wise verification runs.
        self.assertEqual(len(attempts), 7)
        new_phases = [a["phase"] for a in attempts[5:]]
        self.assertEqual(new_phases, [engine.PHASE_VERIFY, engine.PHASE_VERIFY])


class BudgetExhaustedPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-budget-page-"))
        config.DB_PATH = cls.tmp / "budget.db"
        config.TEST_ROOT = REPO_ROOT / "samples" / "pollution"
        database.init_db()
        cls.app = create_app()
        cls.client = cls.app.test_client()

    def test_cap_four_lists_confirmed_shortest_and_incomplete_verify(self):
        resp = self.client.post("/jobs", data={
            "target": SAMPLE_TARGET,
            "prefixes_order": ",".join(SAMPLE_PREFIXES),
            "max_attempts": "4",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_BUDGET_EXHAUSTED, job["note"])
        self.assertEqual(json.loads(job["shortest_json"]), SAMPLE_SHORTEST)
        self.assertEqual(job["verification_complete"], 0)
        self.assertIsNone(job["verification_json"])

        page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
        self.assertIn("预算用尽 · 已确认最短", page)
        self.assertIn("单删验证未完成", page)
        for tid in SAMPLE_SHORTEST:
            self.assertIn(tid, page)
        attempts = database.list_attempts(job_id)
        self.assertEqual(len(attempts), 4)
        # The 4th run directly confirmed the [04,05,target] shortest sequence.
        self.assertEqual(attempts[-1]["verdict"], engine.VERDICT_REPRODUCED)

    def test_recovery_banner_renders_on_job_page(self):
        # Static, fully terminal recovered job in its own DB so the shared
        # worker thread can never race the assertions.
        static_db = self.tmp / "static-page.db"
        old_db = config.DB_PATH
        config.DB_PATH = static_db
        database.init_db()
        try:
            with database.connect() as conn:
                cur = conn.execute(
                    """INSERT INTO jobs(target, prefixes_json, max_attempts,
                                        timeout_seconds, status,
                                        baseline_fingerprint_json, shortest_json,
                                        verification_json, verification_complete,
                                        restart_count, recovery_info_json, note,
                                        created_at, updated_at)
                       VALUES (?, ?, 40, 30, 'reproduced', NULL, ?, ?, 1, 1, ?,
                               'ok', ?, ?)""",
                    (SAMPLE_TARGET, json.dumps(SAMPLE_PREFIXES),
                     json.dumps(SAMPLE_SHORTEST),
                     json.dumps([
                         {"removed": SAMPLE_PREFIXES[3], "verdict": "not_reproduced",
                          "reproduces_after_removal": False, "necessary": True},
                         {"removed": SAMPLE_PREFIXES[4], "verdict": "not_reproduced",
                          "reproduces_after_removal": False, "necessary": True},
                     ]),
                     json.dumps({
                         "reason": "process_restart",
                         "interrupted_attempts": 1,
                         "attempts_persisted": 3,
                         "max_attempts": 40,
                         "remaining_budget": 36,
                         "message": "服务带原数据卷重启：任务 #99 上次停在 running。",
                     }),
                     database._now(), database._now()),
                )
                job_id = cur.lastrowid

            page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
            self.assertEqual(self.client.get(f"/jobs/{job_id}").status_code, 200)
            self.assertIn("重启后自动续跑", page)
            self.assertIn("续跑 ×1", page)
            self.assertIn("单删验证已完成（2/2）", page)
            self.assertIn(SAMPLE_SHORTEST[0], page)
        finally:
            config.DB_PATH = old_db

    def _wait_terminal(self, job_id: int, timeout: float = 60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = database.get_job(job_id)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.2)
        self.fail(f"job {job_id} did not finish in time")


if __name__ == "__main__":
    unittest.main(verbosity=2)
