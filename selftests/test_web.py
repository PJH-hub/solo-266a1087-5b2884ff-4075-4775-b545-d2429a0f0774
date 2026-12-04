"""End-to-end checks for the Flask layer (no network sockets needed)."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(REPO_ROOT))

from app import config, database, engine  # noqa: E402
from app.web import create_app  # noqa: E402

TARGET = "tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account"
PREFIXES = [
    "tests.test_a_noise.TestNoise.test_01_sanity",
    "tests.test_a_noise.TestNoise.test_02_string_ops",
    "tests.test_a_noise.TestNoise.test_03_resets_own_state",
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
]


class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-web-"))
        config.DB_PATH = cls.tmp / "web.db"
        config.TEST_ROOT = REPO_ROOT / "samples" / "pollution"
        cls.app = create_app()
        cls.client = cls.app.test_client()

    def test_01_index_lists_discovered_ids(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(TARGET, body)
        self.assertIn(PREFIXES[0], body)

    def test_02_create_job_rejects_unknown_id(self):
        resp = self.client.post("/jobs", data={
            "target": "tests.nope.DoesNot.exist",
            "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

    def test_03_create_job_and_wait_for_minimized_result(self):
        resp = self.client.post("/jobs", data={
            "target": TARGET,
            "prefixes_order": ",".join(PREFIXES),
            "max_attempts": "40",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_REPRODUCED, job["note"])
        shortest = json.loads(job["shortest_json"])
        self.assertEqual(shortest, [
            "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
            "tests.test_c_account.TestAccountCreation.test_05_creates_account",
            TARGET,
        ])
        verification = json.loads(job["verification_json"])
        self.assertEqual(len(verification), 2)
        self.assertTrue(all(v["necessary"] for v in verification))

        # Job page renders records and the output endpoint serves text.
        page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
        self.assertIn("最短复现序列", page)
        self.assertIn("逐项验证", page)
        attempts = database.list_attempts(job_id)
        out = self.client.get(
            f"/jobs/{job_id}/attempts/{attempts[0]['id']}/output"
        )
        self.assertEqual(out.status_code, 200)
        self.assertIn("AssertionError", out.get_data(as_text=True))

    def test_04_target_alone_job_is_not_reproduced(self):
        resp = self.client.post("/jobs", data={
            "target": TARGET, "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        })
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_NOT_REPRODUCED)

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
