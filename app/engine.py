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
* ``interrupted``       - the attempt row was registered but its result never
                          landed (process killed / service restarted mid-run).
                          It still consumed one budget slot and is undetermined.
* ``pending``           - registered row, attempt currently in flight.

Only ``reproduced`` counts as a real reproduction; the rest of the
non-decisive verdicts are "undetermined" and never treated as success by the
minimizer.

Restart recovery
----------------
Each attempt is registered (``pending``) before its subprocess starts and the
row is updated in place afterwards.  At worker startup
:func:`startup_recover` reconciles orphaned ``pending`` rows to
``interrupted`` and reclaims every job still in ``running``.  :func:`run_job`
is resumable: it rebuilds the budget from persisted attempt rows (one row ==
one consumed slot), reuses decisive persisted verdicts, and continues the
baseline / minimization / item-wise verification phases from a checkpoint
(or by replaying the persisted records for databases written by older
versions).  The job id and the original ``max_attempts`` cap are never
changed.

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

# Verdict values.
VERDICT_REPRODUCED = "reproduced"
VERDICT_NOT_REPRODUCED = "not_reproduced"
VERDICT_TARGET_NOT_RUN = "target_not_run"
VERDICT_CRASHED = "crashed"
VERDICT_TIMEOUT = "timeout"
VERDICT_INTERRUPTED = "interrupted"
VERDICT_PENDING = "pending"
VERDICT_SKIPPED_BUDGET = "skipped_budget"

# Job-level terminal states.
JOB_REPRODUCED = "reproduced"
JOB_NOT_REPRODUCED = "not_reproduced"
JOB_INCONCLUSIVE = "inconclusive"
JOB_BUDGET_EXHAUSTED = "budget_exhausted"
JOB_FAILED = "failed"

TERMINAL_JOB_STATUSES = {
    JOB_REPRODUCED, JOB_NOT_REPRODUCED, JOB_INCONCLUSIVE,
    JOB_BUDGET_EXHAUSTED, JOB_FAILED,
}

# Decisive verdicts that can drive minimization decisions.
DECISIVE = {VERDICT_REPRODUCED, VERDICT_NOT_REPRODUCED}

# Attempts in these states never count as success or failure for minimization.
UNDETERMINED = {
    VERDICT_TARGET_NOT_RUN, VERDICT_CRASHED, VERDICT_TIMEOUT,
    VERDICT_INTERRUPTED,
}

# Checkpoint stage markers.
STAGE_BASELINE = "baseline"
STAGE_MINIMIZE = "minimize"
STAGE_VERIFY = "verify"
STAGE_DONE = "done"


class Budget:
    def __init__(self, limit: int, used: int = 0):
        self.limit = limit
        self.used = used

    def take(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


def _seq_key(sequence: list[str]) -> tuple[str, ...]:
    return tuple(sequence)


def _job_work_root(job_id: int) -> Path:
    """Persistent per-job work root inside the data directory/volume."""
    return config.DB_PATH.parent / "workdirs" / f"job{job_id}"


def run_attempt(job_id: int, seq: int, phase: str, sequence: list[str],
                timeout_seconds: int, work_root: Path,
                expected_fingerprint: dict | None) -> dict:
    """Execute one sequence in a brand-new process + temporary workdir.

    The attempt row is registered *before* the subprocess starts so a kill
    mid-run leaves a durable ``pending`` record that startup recovery turns
    into ``interrupted``.
    """
    attempt_id = database.register_attempt(job_id, seq, phase, sequence)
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
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout_seconds,
                env=_clean_env(),
            )
        except subprocess.TimeoutExpired as exc:
            out = _as_text(exc.stdout)
            err = _as_text(exc.stderr)
            record = {
                "verdict": VERDICT_TIMEOUT, "target_ran": False,
                "target_outcome": None, "fingerprint": None,
                "return_code": None,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "workdir": workdir,
                "output": _truncate(
                    out + ("\n[stderr]\n" if err else "")
                    + err + f"\n[timeout after {timeout_seconds}s]"
                ),
            }
            database.complete_attempt(attempt_id, record)
            return record
        except Exception as exc:  # runner could not even be launched
            record = {
                "verdict": VERDICT_CRASHED, "target_ran": False,
                "target_outcome": None, "fingerprint": None,
                "return_code": None,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "workdir": workdir,
                "output": _truncate(f"[engine] failed to launch runner: {exc!r}"),
            }
            database.complete_attempt(attempt_id, record)
            return record

        stdout, stderr = proc.stdout or "", proc.stderr or ""
        duration_ms = int((time.monotonic() - started) * 1000)
        report = _extract_report(stdout)

        if report is None or report.get("runner_error"):
            record = {
                "verdict": VERDICT_CRASHED, "target_ran": False,
                "target_outcome": None, "fingerprint": None,
                "return_code": proc.returncode,
                "duration_ms": duration_ms, "workdir": workdir,
                "output": _truncate(stdout + "\n[stderr]\n" + stderr),
            }
            database.complete_attempt(attempt_id, record)
            return record

        target = sequence[-1]
        target_result = report.get("results", {}).get(target)
        target_ran = target in report.get("ran", []) and target_result is not None

        if not target_ran:
            verdict = VERDICT_TARGET_NOT_RUN
            fingerprint = None
            target_outcome = None
        else:
            target_outcome = target_result["outcome"]
            fingerprint = target_result.get("fingerprint")
            if target_outcome not in ("fail", "error"):
                verdict = VERDICT_NOT_REPRODUCED
            elif expected_fingerprint is None:
                # Baseline run: any real target failure establishes the reference
                # assertion and counts as the reproduction to minimize from.
                verdict = VERDICT_REPRODUCED
            elif fingerprint and fingerprint.get("signature") == \
                    expected_fingerprint.get("signature"):
                verdict = VERDICT_REPRODUCED
            else:
                # Failed, but at a different assertion / with a different message.
                verdict = VERDICT_NOT_REPRODUCED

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
        database.complete_attempt(attempt_id, record)
        return record
    except Exception as exc:  # pragma: no cover - last-resort guard
        record = {
            "verdict": VERDICT_CRASHED, "target_ran": False,
            "target_outcome": None, "fingerprint": None,
            "return_code": None,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "workdir": workdir,
            "output": _truncate(f"[engine] unexpected attempt error: {exc!r}"),
        }
        try:
            database.complete_attempt(attempt_id, record)
        except Exception:
            pass
        return record


# ---------------------------------------------------------------------------
# Startup recovery
# ---------------------------------------------------------------------------

def startup_recover() -> list[int]:
    """Reconcile orphaned attempts and annotate stale ``running`` jobs.

    Runs once in the worker thread when the process boots against the
    persistent data volume.  Returns the ids of jobs that must be resumed.
    """
    reconciled = database.reconcile_pending_attempts()
    interrupted_by_job: dict[int, int] = {}
    for item in reconciled:
        interrupted_by_job[item["job_id"]] = \
            interrupted_by_job.get(item["job_id"], 0) + 1

    stale_ids: list[int] = []
    for row in database.list_running_jobs():
        job_id = row["id"]
        persisted = database.count_attempts(job_id)
        interrupted_n = interrupted_by_job.get(job_id, 0)
        limit = int(row["max_attempts"])
        info = {
            "reason": "process_restart",
            "interrupted_attempts": interrupted_n,
            "attempts_persisted": persisted,
            "max_attempts": limit,
            "remaining_budget": max(0, limit - persisted),
            "message": (
                f"服务带原数据卷重启：任务 #{job_id} 上次停在 running。"
                f"已落盘试跑 {persisted} 条（判定继续有效）；"
                f"其中 {interrupted_n} 条已登记但结果未落盘，标记为 interrupted "
                f"并各占 1 次预算（按未判定处理）。沿用任务号 #{job_id} 与试跑上限 "
                f"{limit}，从当前进度自动续跑。"
            ),
        }
        database.annotate_recovery(job_id, info)
        stale_ids.append(job_id)
    return stale_ids


# ---------------------------------------------------------------------------
# Resumable job orchestration
# ---------------------------------------------------------------------------

def process_job(job_row) -> None:
    """Entry point used by the worker and the self-tests."""
    run_job(job_row["id"])


def run_job(job_id: int) -> None:
    """Run (or resume) one job to a terminal state. Safe to call after restart."""
    job = database.get_job(job_id)
    if job is None or job["status"] in TERMINAL_JOB_STATUSES:
        return

    try:
        # Defensive: in case startup reconciliation did not run in this process.
        database.reconcile_pending_attempts(job_id)

        job = database.get_job(job_id)
        target = job["target"]
        prefixes = json.loads(job["prefixes_json"])
        limit = int(job["max_attempts"])
        timeout_seconds = int(job["timeout_seconds"])
        original = [*prefixes, target]

        attempts = database.list_attempts(job_id)
        # Every persisted row is one registered/consumed budget slot, including
        # rows reconciled to interrupted.  The original cap is immutable.
        budget = Budget(limit, used=len(attempts))
        work_root = _job_work_root(job_id)
        work_root.mkdir(parents=True, exist_ok=True)

        checkpoint = _load_checkpoint(job)
        # Sequence -> latest verdict from persisted records; lets a resumed
        # minimization honor already-decided runs instead of spending budget
        # re-executing them.
        verdict_cache = {
            _seq_key(rec["sequence"]): rec["verdict"] for rec in
            (_row_record(a) for a in attempts)
        }

        # ---- Phase 1: baseline (reuse the persisted decisive record) ----
        baseline = _find_baseline_decisive(attempts)
        if baseline is None:
            prior_baseline_tries = _count_baseline_segment(attempts)
            for i in range(max(0, 3 - prior_baseline_tries)):
                if not budget.take():
                    break
                is_first = prior_baseline_tries + i == 0
                phase = PHASE_BASELINE if is_first else PHASE_RETRY
                rec = run_attempt(job_id, budget.used, phase, original,
                                  timeout_seconds, work_root, None)
                verdict_cache[_seq_key(original)] = rec["verdict"]
                if rec["verdict"] in DECISIVE:
                    baseline = rec
                    break

        if baseline is None:
            database.update_job(
                job_id, status=JOB_INCONCLUSIVE,
                verification_complete=0,
                note="Baseline never produced a decisive target result "
                     "(target did not run, process crashed/timed out, or the "
                     "registered attempt was interrupted by a restart).",
            )
            _save_stage(job_id, checkpoint, STAGE_DONE)
            return

        if baseline["verdict"] != VERDICT_REPRODUCED:
            database.update_job(
                job_id, status=JOB_NOT_REPRODUCED, verification_complete=0,
                note="Target did not fail at the expected assertion even with "
                     "the full original prefix sequence.",
            )
            _save_stage(job_id, checkpoint, STAGE_DONE)
            return

        fingerprint = baseline["fingerprint"]
        if fingerprint is None and job["baseline_fingerprint_json"]:
            fingerprint = json.loads(job["baseline_fingerprint_json"])
        database.update_job(
            job_id,
            baseline_fingerprint_json=json.dumps(fingerprint, ensure_ascii=False),
        )
        checkpoint.setdefault("version", 2)
        # A checkpoint from a previous (killed) process may already be past
        # baseline; never roll its stage backwards.
        if checkpoint.get("stage") not in (STAGE_MINIMIZE, STAGE_VERIFY):
            checkpoint["stage"] = STAGE_MINIMIZE
        checkpoint["baseline_fingerprint"] = fingerprint
        if not checkpoint.get("current"):
            checkpoint["current"] = list(prefixes)
        database.save_checkpoint(job_id, checkpoint)

        # ---- Phase 2: delta-debugging minimization, order preserved ----
        if checkpoint.get("stage") == STAGE_VERIFY and checkpoint.get(
                "shortest_prefixes") is not None:
            minimized = list(checkpoint["shortest_prefixes"])
        else:
            current = _reconstruct_current(job, attempts, prefixes, checkpoint)
            minimized, exhausted = _minimize(
                job_id, current, target, fingerprint, budget,
                timeout_seconds, work_root, verdict_cache, checkpoint,
            )
            if exhausted:
                # ``minimized`` is the last prefix list whose full sequence was
                # confirmed to fail at the original assertion (each accepted
                # deletion was itself a reproduced run).  Publish it as the
                # best shortest sequence and explicitly mark item-wise
                # verification unfinished.
                confirmed_shortest = [*minimized, target]
                database.update_job(
                    job_id,
                    shortest_json=json.dumps(confirmed_shortest, ensure_ascii=False),
                    verification_complete=0,
                    status=JOB_BUDGET_EXHAUSTED,
                    note="Attempt budget exhausted before minimization and "
                         "item-wise verification could finish. The sequence "
                         "below is the shortest one already confirmed to fail "
                         "at the original assertion; single-deletion "
                         "verification has NOT completed.",
                )
                _save_stage(job_id, checkpoint, STAGE_DONE)
                return

        shortest = [*minimized, target]
        database.update_job(
            job_id, shortest_json=json.dumps(shortest, ensure_ascii=False),
        )
        checkpoint["stage"] = STAGE_VERIFY
        checkpoint["shortest_prefixes"] = list(minimized)
        database.save_checkpoint(job_id, checkpoint)

        # ---- Phase 3: item-wise verification of each retained prefix ----
        initial_items = _load_verify_items(job, attempts, minimized, checkpoint)
        verification, all_verified = _verify_itemwise(
            job_id, minimized, target, fingerprint, budget, timeout_seconds,
            work_root, initial_items, checkpoint,
        )
        complete = bool(all_verified)
        if complete:
            status = JOB_REPRODUCED
            note = ("Shortest reproducing sequence found and every retained "
                    "prefix confirmed necessary by single deletion "
                    "(single-deletion verification complete).")
        else:
            status = JOB_BUDGET_EXHAUSTED
            skipped = [v["removed"] for v in verification
                       if v.get("verdict") == VERDICT_SKIPPED_BUDGET]
            undetermined = [v["removed"] for v in verification
                            if v.get("verdict") in UNDETERMINED]
            still_reproduces = [v["removed"] for v in verification
                                if v.get("reproduces_after_removal") is True]
            details = []
            if skipped:
                details.append(f"budget exhausted before verifying: {', '.join(skipped)}")
            if undetermined:
                details.append(f"undetermined/interrupted: {', '.join(undetermined)}")
            if still_reproduces:
                details.append(f"removal still reproduces: {', '.join(still_reproduces)}")
            note = ("Shortest sequence confirmed but single-deletion verification "
                    "is incomplete" + ("（" + "；".join(details) + "）" if details else "")
                    + ".")
        database.update_job(
            job_id,
            shortest_json=json.dumps(shortest, ensure_ascii=False),
            verification_json=json.dumps(verification, ensure_ascii=False),
            verification_complete=1 if complete else 0,
            status=status,
            note=note,
        )
        _save_stage(job_id, checkpoint, STAGE_DONE)
    except Exception as exc:  # pragma: no cover - defensive guard
        database.update_job(
            job_id, status=JOB_FAILED, note=f"Engine error: {exc!r}",
        )


def _save_stage(job_id: int, checkpoint: dict | None, stage: str) -> None:
    cp = dict(checkpoint or {})
    cp.setdefault("version", 2)
    cp["stage"] = stage
    database.save_checkpoint(job_id, cp)


# ---------------------------------------------------------------------------
# Record reconstruction (used when resuming databases from older versions)
# ---------------------------------------------------------------------------

def _row_record(row) -> dict:
    return {
        "id": row["id"],
        "seq": row["seq"],
        "phase": row["phase"],
        "sequence": json.loads(row["sequence_json"]),
        "verdict": row["verdict"],
        "target_ran": bool(row["target_ran"]),
        "target_outcome": row["target_outcome"],
        "fingerprint": (
            json.loads(row["fingerprint_json"])
            if row["fingerprint_json"] else None
        ),
    }


def _phase_segment(attempts: list, primary_phase: str) -> int:
    """Index of the first row carrying a primary phase, else len(attempts)."""
    for i, row in enumerate(attempts):
        if row["phase"] == primary_phase:
            return i
    return len(attempts)


def _find_baseline_decisive(attempts: list) -> dict | None:
    """First decisive baseline-segment record (baseline + its retries)."""
    cut = min(_phase_segment(attempts, PHASE_MINIMIZE),
              _phase_segment(attempts, PHASE_VERIFY))
    for row in attempts[:cut]:
        rec = _row_record(row)
        if rec["verdict"] in DECISIVE:
            return rec
    return None


def _count_baseline_segment(attempts: list) -> int:
    cut = min(_phase_segment(attempts, PHASE_MINIMIZE),
              _phase_segment(attempts, PHASE_VERIFY))
    return cut


def _load_checkpoint(job) -> dict:
    if job["checkpoint_json"]:
        try:
            cp = json.loads(job["checkpoint_json"])
            if isinstance(cp, dict):
                return cp
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def _reconstruct_current(job, attempts: list, prefixes: list[str],
                         checkpoint: dict) -> list[str]:
    """Recover the minimized prefix list from a checkpoint or record replay."""
    cp_current = checkpoint.get("current")
    if isinstance(cp_current, list) and cp_current:
        return list(cp_current)
    if isinstance(cp_current, list) and not prefixes:
        return []
    current = list(prefixes)
    in_minimize = False
    for row in attempts:
        phase = row["phase"]
        if phase == PHASE_MINIMIZE:
            in_minimize = True
        elif phase == PHASE_VERIFY:
            in_minimize = False
        if in_minimize and row["verdict"] == VERDICT_REPRODUCED:
            seq = json.loads(row["sequence_json"])
            # Every reproduced minimize row is an accepted deletion; its
            # candidate prefixes are exactly the new ``current``.
            current = list(seq[:-1])
    return current


def _verdict_item(removed: str, verdict: str) -> dict:
    reproduces = verdict == VERDICT_REPRODUCED
    return {
        "removed": removed,
        "verdict": verdict,
        "reproduces_after_removal": reproduces,
        "necessary": (not reproduces) if verdict not in UNDETERMINED
        and verdict != VERDICT_SKIPPED_BUDGET else None,
    }


def _reconstruct_verify_items(attempts: list, minimized: list[str]) -> list[dict]:
    """Rebuild item-wise verification results from persisted verify rows."""
    verify_start = _phase_segment(attempts, PHASE_VERIFY)
    if verify_start >= len(attempts):
        return []
    items_by_removed: dict[str, dict] = {}
    last_removed: str | None = None
    minimized_set = set(minimized)
    for row in attempts[verify_start:]:
        rec = _row_record(row)
        if rec["phase"] == PHASE_VERIFY:
            candidate = list(rec["sequence"][:-1])
            candidate_set = set(candidate)
            removed = next(
                (p for p in minimized if p in minimized_set and p not in candidate_set),
                None,
            )
            if removed is None:
                continue
            last_removed = removed
            items_by_removed[removed] = _verdict_item(removed, rec["verdict"])
        elif rec["phase"] == PHASE_RETRY and last_removed is not None:
            # Retry of the same single-deletion candidate as the last primary.
            items_by_removed[last_removed] = _verdict_item(
                last_removed, rec["verdict"]
            )
    return [items_by_removed[r] for r in minimized if r in items_by_removed]


def _load_verify_items(job, attempts: list, minimized: list[str],
                       checkpoint: dict) -> list[dict]:
    cp_items = checkpoint.get("verify_items")
    if isinstance(cp_items, list) and cp_items:
        return list(cp_items)
    if job["verification_json"]:
        try:
            items = json.loads(job["verification_json"])
            if isinstance(items, list) and items:
                return items
        except (json.JSONDecodeError, TypeError):
            pass
    return _reconstruct_verify_items(attempts, minimized)


# ---------------------------------------------------------------------------
# Minimization and item-wise verification
# ---------------------------------------------------------------------------

def _minimize(job_id, prefixes, target, fingerprint, budget: Budget,
              timeout_seconds, work_root, verdict_cache: dict,
              checkpoint: dict) -> tuple[list[str], bool]:
    """Delta-debugging loop.

    Returns ``(minimized_prefixes, budget_exhausted)``.  On exhaustion the
    returned prefixes are the last list whose full sequence was confirmed to
    reproduce (i.e. the best known shortest sequence).  Decisive verdicts
    already present in ``verdict_cache`` (persisted records from before a
    restart) are reused without spending a new budget slot.
    """
    current = list(prefixes)
    # Single pass of "try removing each element, keep removals that still
    # reproduce", repeated until a full pass yields no change.  Relative order
    # is preserved because we only delete elements.
    changed = True
    while changed and current:
        changed = False
        for idx in range(len(current)):
            candidate = current[:idx] + current[idx + 1:]
            sequence = [*candidate, target]
            cached = verdict_cache.get(_seq_key(sequence))
            verdict = cached if cached in DECISIVE else None

            if verdict is None:
                if not budget.take():
                    return current, True
                rec = run_attempt(job_id, budget.used, PHASE_MINIMIZE,
                                  sequence, timeout_seconds, work_root,
                                  fingerprint)
                verdict_cache[_seq_key(sequence)] = rec["verdict"]
                verdict = rec["verdict"]
                if verdict in UNDETERMINED:
                    # Retry once: an undetermined run cannot justify keeping the
                    # case, nor dropping it.
                    if not budget.take():
                        return current, True
                    rec2 = run_attempt(job_id, budget.used, PHASE_RETRY,
                                       sequence, timeout_seconds, work_root,
                                       fingerprint)
                    verdict_cache[_seq_key(sequence)] = rec2["verdict"]
                    verdict = rec2["verdict"]

            if verdict == VERDICT_REPRODUCED:
                current = candidate
                changed = True
                checkpoint["stage"] = STAGE_MINIMIZE
                checkpoint["current"] = list(current)
                database.save_checkpoint(job_id, checkpoint)
                # Publish the newly confirmed shorter sequence immediately so a
                # kill / budget exhaustion still leaves it on the detail page.
                database.update_job(
                    job_id,
                    shortest_json=json.dumps([*current, target],
                                              ensure_ascii=False),
                )
                break  # restart scan on the shortened list
            # not_reproduced / undetermined -> keep the case and continue.
    return current, False


def _verify_itemwise(job_id, prefixes, target, fingerprint, budget: Budget,
                    timeout_seconds, work_root,
                    initial_items: list[dict] | None = None,
                    checkpoint: dict | None = None) -> tuple[list[dict], bool]:
    """Delete each retained prefix once; each must fail to reproduce.

    Items already persisted before a restart (checkpoint / verification_json /
    reconstructed rows) are reused and not re-run.
    """
    initial_by_idx: dict[int, dict] = {}
    for item in initial_items or []:
        removed = item.get("removed")
        if removed in prefixes:
            initial_by_idx[prefixes.index(removed)] = item

    results: list[dict] = []
    all_verified = True
    cp = checkpoint if checkpoint is not None else {}

    for idx, case_id in enumerate(prefixes):
        existing = initial_by_idx.get(idx)
        if existing is not None:
            item = dict(existing)
        else:
            candidate = prefixes[:idx] + prefixes[idx + 1:]
            if not budget.take():
                item = {
                    "removed": case_id,
                    "verdict": VERDICT_SKIPPED_BUDGET,
                    "reproduces_after_removal": None,
                    "necessary": None,
                }
            else:
                rec = run_attempt(job_id, budget.used, PHASE_VERIFY,
                                 [*candidate, target], timeout_seconds,
                                 work_root, fingerprint)
                verdict = rec["verdict"]
                if verdict in UNDETERMINED and budget.take():
                    # One retry for flakiness; undetermined never counts as verified.
                    rec = run_attempt(job_id, budget.used, PHASE_RETRY,
                                     [*candidate, target], timeout_seconds,
                                     work_root, fingerprint)
                    verdict = rec["verdict"]
                item = _verdict_item(case_id, verdict)

        results.append(item)
        if (item.get("verdict") in UNDETERMINED
                or item.get("verdict") == VERDICT_SKIPPED_BUDGET
                or item.get("reproduces_after_removal") is True):
            all_verified = False

        # Durable progress: a restart can resume exactly after this item.
        database.update_job(
            job_id, verification_json=json.dumps(results, ensure_ascii=False)
        )
        cp["verify_items"] = list(results)
        database.save_checkpoint(job_id, cp)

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
