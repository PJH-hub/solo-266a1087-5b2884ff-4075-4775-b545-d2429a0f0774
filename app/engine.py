"""Minimization engine: runs sequences in fresh processes and classifies them.

Outcome model (per attempt)
---------------------------
* ``reproduced``        - target ran and failed at the *same* assertion as the
                          baseline (fingerprint match).
* ``not_reproduced``    - target ran but did not fail at that assertion
                          (passed, or failed elsewhere).
* ``target_not_run``    - the process finished but the target never executed.
* ``crashed``           - the process died / runner failed / unparseable output.
* ``timeout``           - the process exceeded the per-run timeout.

Only ``reproduced`` counts as a real reproduction; the last three are
"undetermined" and never treated as success by the minimizer.

Minimization is a delta-debugging style loop that always keeps the relative
order of prefix cases.  After a shortest sequence is found, every retained
prefix is removed one at a time and each removal must be shown *not* to
reproduce before the job is marked ``reproduced`` (item-wise verified).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config, database

# Attempt phases stored alongside each run record.
PHASE_BASELINE = "baseline"
PHASE_MINIMIZE = "minimize"
PHASE_VERIFY = "itemwise-verify"
PHASE_RETRY = "retry"

# Job-level terminal states.
JOB_REPRODUCED = "reproduced"
JOB_NOT_REPRODUCED = "not_reproduced"
JOB_INCONCLUSIVE = "inconclusive"
JOB_BUDGET_EXHAUSTED = "budget_exhausted"
JOB_FAILED = "failed"

# Attempts in these states never count as success or failure for minimization.
UNDETERMINED = {"target_not_run", "crashed", "timeout"}


class Budget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def take(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


def run_attempt(job_id: int, seq: int, phase: str, sequence: list[str],
                timeout_seconds: int, work_root: Path,
                expected_fingerprint: dict | None) -> dict:
    """Execute one sequence in a brand-new process + temporary workdir."""
    work_root.mkdir(parents=True, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix=f"job{job_id}_a{seq}_", dir=work_root)
    cmd = [
        sys.executable, "-I", str(config.RUNNER_SCRIPT),
        "--root", str(config.TEST_ROOT.resolve()),
        "--workdir", workdir,
        "--ids", *sequence,
    ]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_seconds,
            env=_clean_env(),
        )
    except subprocess.TimeoutExpired as exc:
        out = _as_text(exc.stdout)
        err = _as_text(exc.stderr)
        record = {
            "verdict": "timeout", "target_ran": False, "target_outcome": None,
            "fingerprint": None, "return_code": None,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "workdir": workdir,
            "output": _truncate(
                out + ("\n[stderr]\n" if err else "")
                + err + f"\n[timeout after {timeout_seconds}s]"
            ),
        }
        database.add_attempt(job_id, seq, phase, sequence, record)
        return record

    stdout, stderr = proc.stdout or "", proc.stderr or ""
    duration_ms = int((time.monotonic() - started) * 1000)
    report = _extract_report(stdout)

    if report is None or report.get("runner_error"):
        record = {
            "verdict": "crashed", "target_ran": False, "target_outcome": None,
            "fingerprint": None, "return_code": proc.returncode,
            "duration_ms": duration_ms, "workdir": workdir,
            "output": _truncate(stdout + "\n[stderr]\n" + stderr),
        }
        database.add_attempt(job_id, seq, phase, sequence, record)
        return record

    target = sequence[-1]
    target_result = report.get("results", {}).get(target)
    target_ran = target in report.get("ran", []) and target_result is not None

    if not target_ran:
        verdict = "target_not_run"
        fingerprint = None
        target_outcome = None
    else:
        target_outcome = target_result["outcome"]
        fingerprint = target_result.get("fingerprint")
        if target_outcome not in ("fail", "error"):
            verdict = "not_reproduced"
        elif expected_fingerprint is None:
            # Baseline run: any real target failure establishes the reference
            # assertion and counts as the reproduction to minimize from.
            verdict = "reproduced"
        elif fingerprint and fingerprint.get("signature") == \
                expected_fingerprint.get("signature"):
            verdict = "reproduced"
        else:
            # Failed, but at a different assertion / with a different message.
            verdict = "not_reproduced"

    record = {
        "verdict": verdict,
        "target_ran": target_ran,
        "target_outcome": target_outcome,
        "fingerprint": fingerprint,
        "return_code": proc.returncode,
        "duration_ms": duration_ms,
        "workdir": workdir,
        "output": _truncate(
            stdout + "\n[stderr/unittest output]\n" + stderr
            + "\n[parsed report]\n" + json.dumps(report, ensure_ascii=False, indent=2)
        ),
    }
    database.add_attempt(job_id, seq, phase, sequence, record)
    return record


def process_job(job_row) -> None:
    job_id = job_row["id"]
    target = job_row["target"]
    prefixes = json.loads(job_row["prefixes_json"])
    budget = Budget(job_row["max_attempts"])
    timeout_seconds = job_row["timeout_seconds"]

    work_root = Path(tempfile.mkdtemp(prefix=f"job{job_id}_root_"))
    work_root.mkdir(parents=True, exist_ok=True)
    original = [*prefixes, target]

    try:
        # ---- Phase 1: baseline, original order, a couple of undetermined retries
        baseline = None
        for attempt_index in range(3):
            if not budget.take():
                break
            phase = PHASE_BASELINE if attempt_index == 0 else PHASE_RETRY
            rec = run_attempt(job_id, budget.used, phase, original,
                              timeout_seconds, work_root, None)
            if rec["verdict"] in ("reproduced", "not_reproduced"):
                baseline = rec
                break
            # undetermined -> retry while budget allows
        if baseline is None:
            database.update_job(
                job_id, status=JOB_INCONCLUSIVE,
                note="Baseline never produced a decisive target result "
                     "(target did not run, process crashed or timed out).",
            )
            return
        if baseline["verdict"] != "reproduced":
            database.update_job(
                job_id, status=JOB_NOT_REPRODUCED,
                note="Target did not fail at the expected assertion even with "
                     "the full original prefix sequence.",
            )
            return

        fingerprint = baseline["fingerprint"]
        database.update_job(
            job_id, baseline_fingerprint_json=json.dumps(fingerprint)
        )

        # ---- Phase 2: delta-debugging minimization, order preserved
        current = list(prefixes)  # target always implicit at the end
        minimized = _minimize(job_id, current, target, fingerprint, budget,
                              timeout_seconds, work_root)
        if minimized is None:
            database.update_job(
                job_id, status=JOB_BUDGET_EXHAUSTED,
                shortest_json=json.dumps([*current, target]),
                note="Attempt budget exhausted before minimization and "
                     "item-wise verification could finish.",
            )
            return

        # ---- Phase 3: item-wise verification of each retained prefix
        shortest = [*minimized, target]
        verification, all_verified = _verify_itemwise(
            job_id, minimized, target, fingerprint, budget, timeout_seconds,
            work_root,
        )
        database.update_job(
            job_id,
            shortest_json=json.dumps(shortest),
            verification_json=json.dumps(verification, ensure_ascii=False),
            status=(JOB_REPRODUCED if all_verified else JOB_BUDGET_EXHAUSTED),
            note=("Shortest reproducing sequence found and every retained "
                  "prefix confirmed necessary by single deletion."
                  if all_verified else
                  "Shortest sequence found but the attempt budget ran out "
                  "before every retained prefix could be item-wise verified."),
        )
    except Exception as exc:  # pragma: no cover - defensive guard
        database.update_job(
            job_id, status=JOB_FAILED, note=f"Engine error: {exc!r}",
        )


def _minimize(job_id, prefixes, target, fingerprint, budget: Budget,
              timeout_seconds, work_root) -> list[str] | None:
    """Delta-debugging loop; returns minimized prefixes or None on budget."""
    current = list(prefixes)
    # Single pass of "try removing each element, keep removals that still
    # reproduce", repeated until a full pass yields no change.  Relative order
    # is preserved because we only delete elements.
    changed = True
    while changed and current:
        changed = False
        for idx in range(len(current)):
            if not budget.take():
                return None
            candidate = current[:idx] + current[idx + 1:]
            rec = run_attempt(job_id, budget.used, PHASE_MINIMIZE,
                              [*candidate, target], timeout_seconds, work_root,
                              fingerprint)
            if rec["verdict"] == "reproduced":
                current = candidate
                changed = True
                break  # restart scan on the shortened list
            if rec["verdict"] in UNDETERMINED:
                # Retry once: an undetermined run cannot justify keeping the
                # case, nor dropping it.
                if not budget.take():
                    return None
                rec2 = run_attempt(job_id, budget.used, PHASE_RETRY,
                                   [*candidate, target], timeout_seconds,
                                   work_root, fingerprint)
                if rec2["verdict"] == "reproduced":
                    current = candidate
                    changed = True
                    break
                # Otherwise keep the case (conservative) and continue.
    return current


def _verify_itemwise(job_id, prefixes, target, fingerprint, budget: Budget,
                     timeout_seconds, work_root) -> tuple[list[dict], bool]:
    """Delete each retained prefix once; each must fail to reproduce."""
    results = []
    all_verified = True
    for idx, case_id in enumerate(prefixes):
        candidate = prefixes[:idx] + prefixes[idx + 1:]
        if not budget.take():
            results.append({
                "removed": case_id, "verdict": "skipped_budget",
                "reproduces_after_removal": None,
            })
            all_verified = False
            continue
        rec = run_attempt(job_id, budget.used, PHASE_VERIFY,
                          [*candidate, target], timeout_seconds, work_root,
                          fingerprint)
        verdict = rec["verdict"]
        if verdict in UNDETERMINED and budget.take():
            # One retry for flakiness; undetermined never counts as "verified".
            rec = run_attempt(job_id, budget.used, PHASE_RETRY,
                              [*candidate, target], timeout_seconds, work_root,
                              fingerprint)
            verdict = rec["verdict"]
        reproduces = verdict == "reproduced"
        if reproduces or verdict in UNDETERMINED:
            all_verified = False
        results.append({
            "removed": case_id,
            "verdict": verdict,
            "reproduces_after_removal": reproduces,
            "necessary": not reproduces if verdict not in UNDETERMINED else None,
        })
    return results, all_verified


def _extract_report(stdout: str) -> dict | None:
    begin = stdout.find("@@@DDM_RESULT_BEGIN@@@")
    end = stdout.find("@@@DDM_RESULT_END@@@")
    if begin == -1 or end == -1 or end < begin:
        return None
    payload = stdout[begin:end].splitlines()[1:]
    try:
        return json.loads("\n".join(payload))
    except json.JSONDecodeError:
        return None


def _clean_env() -> dict:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if "TZ" in os.environ:
        env["TZ"] = os.environ["TZ"]
    home = os.environ.get("HOME")
    if home:
        env["HOME"] = home
    return env


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _truncate(text: str, limit: int = 200_000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more chars]"
