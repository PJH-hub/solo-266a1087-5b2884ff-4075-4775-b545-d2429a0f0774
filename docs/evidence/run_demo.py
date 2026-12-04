#!/usr/bin/env python3
"""End-to-end recovery demonstration for the unittest-order minimizer.

Runs the REAL Gunicorn stack (the same command/entrypoint the Docker image
uses) against persistent SQLite "volume" directories, performs forced
SIGKILL stops mid-investigation, restarts against the same volume, and
collects the original job pages + DB state as evidence.

Scenarios
---------
A. vol-old : job created by the ORIGINAL baseline code (extracted from git
             HEAD), killed mid-minimization; then the FIXED code starts on the
             same volume and reconstructs/resumes from persisted records.
B. vol-new : job created by the fixed code; killed while an attempt row is
             'pending' (registered, result not persisted); restart marks it
             interrupted (counts budget) and resumes with the same job id/cap.
C. vol-budget : cap=4 job runs to budget_exhausted; the original job page must
             list the confirmed shortest [04,05,target] and mark verification
             incomplete.

This script is orchestration-only (stdlib); the servers run the project code.
"""
from __future__ import annotations

import http.client
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
import urllib.parse
from pathlib import Path

DEMO = Path("/tmp/ddm-demo")
EVID = DEMO / "evidence"
WORKSPACE = Path("/workspace")
ORIGINAL = Path("/tmp/ddm-original")
PY = "/usr/bin/python3"

PREFIXES = [
    "tests.test_a_noise.TestNoise.test_01_sanity",
    "tests.test_a_noise.TestNoise.test_02_string_ops",
    "tests.test_a_noise.TestNoise.test_03_resets_own_state",
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
]
TARGET = "tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account"

results_log: list[str] = []


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    results_log.append(line)


def db_connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def db_scalar(db_path: Path, sql: str, args=()):
    conn = db_connect(db_path)
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def db_rows(db_path: Path, sql: str, args=()):
    conn = db_connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def wait_http(port: int, path: str = "/", timeout: float = 40.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def start_server(name: str, port: int, db_path: Path, test_root: Path,
                 app_dir: Path) -> subprocess.Popen:
    log_path = EVID / f"{name}-server.log"
    log_f = open(log_path, "wb")
    env = os.environ.copy()
    env.update({
        "HOME": "/home/node",
        "PATH": "/usr/local/bin:/usr/bin:/bin:/home/node/.local/bin",
        "PYTHONPATH": str(app_dir),
        "PYTHONUNBUFFERED": "1",
        "DDM_TEST_ROOT": str(test_root),
        "DDM_TEST_PATTERN": "test_*.py",
        "DDM_DB_PATH": str(db_path),
        "DDM_DEFAULT_MAX_ATTEMPTS": "40",
        "DDM_RUN_TIMEOUT": "60",
        "DDM_POLL_INTERVAL_MS": "1000",
    })
    proc = subprocess.Popen(
        [PY, "-m", "gunicorn", "--bind", f"127.0.0.1:{port}",
         "--workers", "1", "--threads", "8", "--timeout", "120",
         "wsgi:app"],
        cwd=str(app_dir), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if not wait_http(port):
        log(f"!!! server {name} did not come up; log tail:")
        print(log_path.read_text(errors="replace")[-3000:])
        raise RuntimeError(f"server {name} failed to start")
    log(f"server {name} up on port {port} (pid {proc.pid}, log {log_path})")
    return proc


def kill_group(proc: subprocess.Popen, name: str) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
        log(f"forced SIGKILL to process group {pgid} of {name}")
    except ProcessLookupError:
        log(f"{name} already gone")
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    time.sleep(1.0)


def post_job(port: int, max_attempts: int) -> int:
    body = (
        f"target={urllib.parse.quote(TARGET)}"
        f"&prefixes_order={urllib.parse.quote(','.join(PREFIXES))}"
        f"&max_attempts={max_attempts}&timeout_seconds=30"
    ).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", "/jobs", body=body,
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    resp = conn.getresponse()
    location = resp.getheader("Location")
    resp.read()
    conn.close()
    assert resp.status == 302, (resp.status, location)
    job_id = int(location.rstrip("/").split("/")[-1])
    log(f"POST /jobs -> 302 Location {location} => job #{job_id}")
    return job_id


def fetch_page(port: int, job_id: int) -> str:
    with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/jobs/{job_id}", timeout=10) as r:
        return r.read().decode("utf-8", errors="replace")


def wait_terminal(db_path: Path, job_id: int, timeout: float = 120.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        conn = db_connect(db_path)
        try:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        finally:
            conn.close()
        if row and row["status"] != last:
            log(f"  job #{job_id} status -> {row['status']}")
            last = row["status"]
        if row and row["status"] not in ("queued", "running"):
            return dict(row)
        time.sleep(0.25)
    raise TimeoutError(f"job {job_id} did not finish")


def dump_db_state(db_path: Path, job_id: int, label: str) -> None:
    lines = [f"=== DB state {label} ({db_path}) ==="]
    job = db_rows(db_path, "SELECT * FROM jobs WHERE id=?", (job_id,))
    if job:
        j = job[0]
        for k in ("id", "status", "max_attempts", "restart_count",
                  "baseline_fingerprint_json", "shortest_json",
                  "verification_json", "verification_complete",
                  "recovery_info_json", "note"):
            lines.append(f"job.{k} = {j.get(k)}")
    attempts = db_rows(
        db_path,
        "SELECT id, seq, phase, verdict, target_ran, duration_ms, "
        "substr(sequence_json,1,200) AS seq_json FROM attempts "
        "WHERE job_id=? ORDER BY seq", (job_id,))
    lines.append(f"attempts ({len(attempts)}):")
    for a in attempts:
        lines.append(
            f"  id={a['id']} seq={a['seq']} phase={a['phase']} "
            f"verdict={a['verdict']} target_ran={a['target_ran']} "
            f"{a['duration_ms']}ms seq={a['seq_json']}")
    out = "\n".join(lines)
    (EVID / f"db-{label}.txt").write_text(out, encoding="utf-8")
    log(out.replace("\n", "\n  "))


def watch_and_kill_at_count(db_path: Path, proc: subprocess.Popen,
                            min_attempts: int, name: str,
                            pending_only: bool = False,
                            deadline_s: float = 40.0) -> None:
    """Poll the DB; kill the server group once the trigger condition holds."""
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            if pending_only:
                n = db_scalar(
                    db_path,
                    "SELECT COUNT(*) FROM attempts WHERE verdict='pending'")
                trigger = n and n > 0
            else:
                n = db_scalar(
                    db_path, "SELECT COUNT(*) FROM attempts WHERE job_id=1")
                trigger = n >= min_attempts
            if trigger:
                log(f"kill trigger ({name}): pending={n if pending_only else n}")
                kill_group(proc, name)
                return
        except sqlite3.Error:
            pass
        time.sleep(0.02)
    raise TimeoutError(f"kill trigger never reached for {name}")


def scenario_a_old_volume_upgrade() -> None:
    log("=" * 70)
    log("SCENARIO A: original baseline code creates job, forced kill, "
        "fixed code resumes on same volume")
    db = DEMO / "vol-old" / "minimizer.db"
    if db.exists():
        db.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()

    old = start_server("A-old", 8011, db, ORIGINAL / "samples" / "pollution",
                       ORIGINAL)
    try:
        job_id = post_job(8011, 40)
        assert job_id == 1
        watch_and_kill_at_count(db, old, min_attempts=3, name="A-old-midrun")
    finally:
        if old.poll() is None:
            kill_group(old, "A-old-cleanup")

    dump_db_state(db, 1, "A-before-restart")
    page_before = None  # server is down; the stuck page would show running

    fixed = start_server("A-fixed", 8012, db,
                          WORKSPACE / "samples" / "pollution", WORKSPACE)
    try:
        terminal = wait_terminal(db, 1, timeout=120)
        dump_db_state(db, 1, "A-after-recovery")
        page = fetch_page(8012, 1)
        (EVID / "A-job-page.html").write_text(page, encoding="utf-8")
        checks = {
            "recovery banner": "重启后自动续跑" in page,
            "same job #1 heading": "任务 #1" in page,
            "canonical shortest 04": SAMPLE_SHORTEST_A[0] in page,
            "canonical shortest 05": SAMPLE_SHORTEST_A[1] in page,
            "target": TARGET in page,
            "verification complete badge": "单删验证已完成（2/2）" in page,
            "status reproduced pill": 'pill reproduced' in page,
        }
        for k, v in checks.items():
            log(f"  A page check [{k}]: {'PASS' if v else 'FAIL'}")
        (EVID / "A-checks.json").write_text(
            json.dumps({"terminal": terminal, "checks": checks},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        assert terminal["status"] == "reproduced", terminal
        assert all(checks.values()), checks
    finally:
        kill_group(fixed, "A-fixed-end")


SAMPLE_SHORTEST_A = [
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
]


def scenario_b_pending_interrupted() -> None:
    log("=" * 70)
    log("SCENARIO B: fixed code killed with a pending registered attempt; "
        "restart marks it interrupted and resumes")
    db = DEMO / "vol-new" / "minimizer.db"
    if db.exists():
        db.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()

    srv = start_server("B-first", 8013, db,
                       WORKSPACE / "samples" / "pollution", WORKSPACE)
    try:
        job_id = post_job(8013, 40)
        assert job_id == 1
        watch_and_kill_at_count(db, srv, min_attempts=99,
                                name="B-pending", pending_only=True)
    finally:
        if srv.poll() is None:
            kill_group(srv, "B-first-cleanup")

    pending = db_rows(db, "SELECT seq, phase, verdict FROM attempts")
    log("B rows right after kill: " + json.dumps(pending, ensure_ascii=False))
    (EVID / "B-before-restart.json").write_text(
        json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
    assert any(r["verdict"] == "pending" for r in pending), \
        "expected a pending registered row at kill time"

    srv2 = start_server("B-restarted", 8013, db,
                         WORKSPACE / "samples" / "pollution", WORKSPACE)
    try:
        terminal = wait_terminal(db, 1, timeout=120)
        dump_db_state(db, 1, "B-after-recovery")
        page = fetch_page(8013, 1)
        (EVID / "B-job-page.html").write_text(page, encoding="utf-8")
        attempts = db_rows(db, "SELECT seq, verdict, phase FROM attempts "
                               "WHERE job_id=1 ORDER BY seq")
        interrupted = [a for a in attempts if a["verdict"] == "interrupted"]
        checks = {
            "one interrupted row": len(interrupted) == 1,
            "interrupted is seq 1": bool(interrupted and interrupted[0]["seq"] == 1),
            "recovery banner": "重启后自动续跑" in page,
            "banner mentions interrupted count 1": "中断登记 <strong>1</strong>" in page,
            "resume marker x1": "续跑 ×1" in page,
            "same cap 40 shown": "试跑上限 40" in page,
            "canonical shortest 04": SAMPLE_SHORTEST_A[0] in page,
            "verification complete": "单删验证已完成（2/2）" in page,
            "job reproduced": terminal["status"] == "reproduced",
            "budget respected (<=40 rows)": len(attempts) <= 40,
            "interrupted legend rendered": "pill interrupted" in page,
        }
        for k, v in checks.items():
            log(f"  B check [{k}]: {'PASS' if v else 'FAIL'}")
        (EVID / "B-checks.json").write_text(
            json.dumps({"terminal": terminal, "attempts": attempts,
                        "checks": checks}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        assert terminal["status"] == "reproduced", terminal
        assert all(checks.values()), checks
    finally:
        kill_group(srv2, "B-restarted-end")


def scenario_c_budget_exhausted_page() -> None:
    log("=" * 70)
    log("SCENARIO C: cap=4 budget exhaustion; page lists confirmed shortest "
        "and verification status")
    db = DEMO / "vol-budget" / "minimizer.db"
    if db.exists():
        db.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()

    srv = start_server("C-budget", 8014, db,
                        WORKSPACE / "samples" / "pollution", WORKSPACE)
    try:
        job_id = post_job(8014, 4)
        assert job_id == 1
        terminal = wait_terminal(db, 1, timeout=90)
        dump_db_state(db, 1, "C-budget-final")
        page = fetch_page(8014, 1)
        (EVID / "C-job-page.html").write_text(page, encoding="utf-8")
        shortest = json.loads(terminal["shortest_json"] or "[]")
        checks = {
            "status budget_exhausted": terminal["status"] == "budget_exhausted",
            "shortest is [04,05,target]": shortest == [*SAMPLE_SHORTEST_A, TARGET],
            "page badge budget confirmed": "预算用尽 · 已确认最短" in page,
            "page verification incomplete": "单删验证未完成" in page,
            "page lists 04": SAMPLE_SHORTEST_A[0] in page,
            "page lists 05": SAMPLE_SHORTEST_A[1] in page,
            "exactly 4 attempt rows": db_scalar(
                db, "SELECT COUNT(*) FROM attempts WHERE job_id=1") == 4,
        }
        for k, v in checks.items():
            log(f"  C check [{k}]: {'PASS' if v else 'FAIL'}")
        (EVID / "C-checks.json").write_text(
            json.dumps({"terminal": terminal, "shortest": shortest,
                        "checks": checks}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        assert all(checks.values()), checks
    finally:
        kill_group(srv, "C-budget-end")


def main() -> int:
    try:
        scenario_a_old_volume_upgrade()
        scenario_b_pending_interrupted()
        scenario_c_budget_exhausted_page()
        log("=" * 70)
        log("ALL DEMO SCENARIOS PASSED")
        (EVID / "demo-log.txt").write_text("\n".join(results_log),
                                           encoding="utf-8")
        return 0
    except Exception as exc:
        log(f"DEMO FAILED: {exc!r}")
        (EVID / "demo-log.txt").write_text("\n".join(results_log),
                                           encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())
