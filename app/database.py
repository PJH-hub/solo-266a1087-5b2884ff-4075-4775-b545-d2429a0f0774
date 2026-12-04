"""SQLite persistence for jobs, attempts and verification records.

Recovery model
--------------
Every attempt is *registered* (a row with ``verdict='pending'``) **before**
its subprocess is started and then updated in place with the final verdict.
If the process is killed / the container restarts while an attempt is in
flight, that row stays ``pending``.  On startup the worker reconciles every
such row to ``interrupted`` (中断): it is a registered attempt whose result
was never persisted, it still consumed one budget slot, and it is treated as
undetermined by the minimizer.

Jobs left in ``running`` by a dead process are reclaimed by the worker's
startup recovery and resumed from the persisted records / checkpoint.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    prefixes_json TEXT NOT NULL,
    max_attempts INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    status TEXT NOT NULL,
    baseline_fingerprint_json TEXT,
    shortest_json TEXT,
    verification_json TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    seq INTEGER NOT NULL,
    phase TEXT NOT NULL,
    sequence_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    target_ran INTEGER NOT NULL,
    target_outcome TEXT,
    fingerprint_json TEXT,
    return_code INTEGER,
    duration_ms INTEGER,
    workdir TEXT,
    output TEXT,
    created_at TEXT NOT NULL
);
"""

# Columns added by the recovery feature.  CREATE TABLE IF NOT EXISTS does
# not alter existing databases (the "original data volume" case), so these
# are applied with ALTER TABLE in init_db().
_JOB_MIGRATIONS = {
    "checkpoint_json": "TEXT",
    "recovery_info_json": "TEXT",
    "restart_count": "INTEGER NOT NULL DEFAULT 0",
    "verification_complete": "INTEGER NOT NULL DEFAULT 0",
}

_lock = threading.Lock()

# Verdict used for an attempt row that has been registered but whose result
# has not been written yet (process still running or killed mid-attempt).
PENDING_VERDICT = "pending"
# Final marker applied to pending rows found orphaned at startup.
INTERRUPTED_VERDICT = "interrupted"

_INTERRUPTED_OUTPUT_TEMPLATE = (
    "[重启恢复] 该试跑已登记（seq={seq}，阶段={phase}），但结果未落盘："
    "执行该试跑的进程在结束前被强制停止或服务重启。\n"
    "已将其标记为 interrupted（中断），按未判定处理；"
    "该次登记仍占用 1 次试跑预算。\n"
    "请求序列：{sequence}\n"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    job_cols = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    for name, decl in _JOB_MIGRATIONS.items():
        if name not in job_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")
    # Helpful index for the recovery sweep.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_attempts_job_seq "
        "ON attempts(job_id, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)"
    )


def init_db() -> None:
    with _lock, connect() as conn:
        conn.executescript(_SCHEMA)
        _migrate(conn)


def create_job(target: str, prefixes: list[str], max_attempts: int,
               timeout_seconds: int) -> int:
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO jobs(target, prefixes_json, max_attempts, timeout_seconds,
                                status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
            (target, json.dumps(prefixes), max_attempts, timeout_seconds,
             _now(), _now()),
        )
        return cur.lastrowid


def get_job(job_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def list_jobs(limit: int = 50) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()


def list_running_jobs() -> list[sqlite3.Row]:
    """Jobs claimed by a previous (possibly dead) worker but never terminal."""
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM jobs WHERE status='running' ORDER BY id"
        ).fetchall()


def list_attempts(job_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY seq, id", (job_id,)
        ).fetchall()


def count_attempts(job_id: int) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE job_id=?", (job_id,)
        ).fetchone()[0]


def next_seq(job_id: int) -> int:
    """Next 1-based attempt sequence number (always contiguous per job)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM attempts WHERE job_id=?",
            (job_id,),
        ).fetchone()
        return int(row[0])


def add_attempt(job_id: int, seq: int, phase: str, sequence: list[str],
                record: dict) -> None:
    """Insert a fully resolved attempt record (used by tests / legacy callers)."""
    with _lock, connect() as conn:
        conn.execute(
            """INSERT INTO attempts(job_id, seq, phase, sequence_json, verdict,
                                    target_ran, target_outcome, fingerprint_json,
                                    return_code, duration_ms, workdir, output,
                                    created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id, seq, phase, json.dumps(sequence), record["verdict"],
                1 if record.get("target_ran") else 0,
                record.get("target_outcome"),
                json.dumps(record.get("fingerprint"))
                if record.get("fingerprint") else None,
                record.get("return_code"), record.get("duration_ms"),
                record.get("workdir"), record.get("output"), _now(),
            ),
        )


def register_attempt(job_id: int, seq: int, phase: str,
                    sequence: list[str]) -> int:
    """Durably reserve one budget slot and create the in-flight row.

    The row starts at ``verdict='pending'``; :func:`complete_attempt` fills
    in the result.  A row still pending after a restart is reconciled to
    ``interrupted`` by :func:`reconcile_pending_attempts`.
    """
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO attempts(job_id, seq, phase, sequence_json, verdict,
                                    target_ran, created_at)
               VALUES (?, ?, ?, ?, ?, 0, ?)""",
            (job_id, seq, phase, json.dumps(sequence, ensure_ascii=False),
             PENDING_VERDICT, _now()),
        )
        return int(cur.lastrowid)


def complete_attempt(attempt_id: int, record: dict) -> None:
    """Fill the result of a previously registered attempt row."""
    with _lock, connect() as conn:
        conn.execute(
            """UPDATE attempts
               SET verdict=?, target_ran=?, target_outcome=?, fingerprint_json=?,
                   return_code=?, duration_ms=?, workdir=?, output=?
               WHERE id=?""",
            (
                record["verdict"],
                1 if record.get("target_ran") else 0,
                record.get("target_outcome"),
                json.dumps(record.get("fingerprint"), ensure_ascii=False)
                if record.get("fingerprint") else None,
                record.get("return_code"), record.get("duration_ms"),
                record.get("workdir"), record.get("output"),
                attempt_id,
            ),
        )


def reconcile_pending_attempts(job_id: int | None = None) -> list[dict]:
    """Mark orphaned ``pending`` rows as ``interrupted``.

    Called once at worker startup (``job_id=None`` reconciles every job) and
    defensively at the start of resuming a job.  Returns the reconciled rows
    as plain dicts so callers can surface the recovery summary.
    """
    sql = ("SELECT id, job_id, seq, phase, sequence_json FROM attempts "
           "WHERE verdict=?")
    params: list = [PENDING_VERDICT]
    if job_id is not None:
        sql += " AND job_id=?"
        params.append(job_id)
    reconciled: list[dict] = []
    with _lock, connect() as conn:
        rows = conn.execute(sql, params).fetchall()
        for row in rows:
            try:
                sequence = json.loads(row["sequence_json"])
                sequence_text = " → ".join(sequence)
            except (json.JSONDecodeError, TypeError):
                sequence = []
                sequence_text = row["sequence_json"] or ""
            output = _INTERRUPTED_OUTPUT_TEMPLATE.format(
                seq=row["seq"], phase=row["phase"], sequence=sequence_text,
            )
            conn.execute(
                """UPDATE attempts
                   SET verdict=?, target_ran=0, target_outcome=NULL,
                       fingerprint_json=NULL, output=?
                   WHERE id=?""",
                (INTERRUPTED_VERDICT, output, row["id"]),
            )
            reconciled.append({
                "id": row["id"], "job_id": row["job_id"], "seq": row["seq"],
                "phase": row["phase"], "sequence": sequence,
            })
    return reconciled


def save_checkpoint(job_id: int, checkpoint: dict) -> None:
    with _lock, connect() as conn:
        conn.execute(
            "UPDATE jobs SET checkpoint_json=?, updated_at=? WHERE id=?",
            (json.dumps(checkpoint, ensure_ascii=False), _now(), job_id),
        )


def annotate_recovery(job_id: int, info: dict) -> None:
    """Record that this job was reclaimed after a restart."""
    info = dict(info)
    info["recovered_at"] = _now()
    with _lock, connect() as conn:
        conn.execute(
            """UPDATE jobs
               SET recovery_info_json=?, restart_count=restart_count+1,
                   updated_at=?
               WHERE id=?""",
            (json.dumps(info, ensure_ascii=False), _now(), job_id),
        )


def update_job(job_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{k}=?" for k in fields)
    # Callers pass *_json fields already serialized; store them as-is.
    values = list(fields.values())
    values.append(job_id)
    with _lock, connect() as conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id=?", values)


def next_queued_job() -> sqlite3.Row | None:
    """Atomically claim one queued job."""
    with _lock, connect() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status='running', updated_at=? WHERE id=?",
            (_now(), row["id"]),
        )
        return row
