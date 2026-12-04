"""SQLite persistence for jobs, attempts and verification records."""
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

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with _lock, connect() as conn:
        conn.executescript(_SCHEMA)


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


def list_attempts(job_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY seq", (job_id,)
        ).fetchall()


def add_attempt(job_id: int, seq: int, phase: str, sequence: list[str],
                record: dict) -> None:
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
